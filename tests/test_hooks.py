# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Tests for prek hook configuration, worktree-safe installation, and text hygiene."""

import gzip
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import sys
import tarfile
from pathlib import Path
from typing import TYPE_CHECKING, Self

import anyio
import pytest

from git_helpers import ProcessResult, git_bin, isolated_git_env, run_git

if TYPE_CHECKING:
    import urllib.request
    from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_HADOLINT_SCRIPT = REPO_ROOT / "scripts" / "check_hadolint.py"
CHECK_TOML_SCRIPT = REPO_ROOT / "scripts" / "check_toml.py"
INSTALL_HOOKS_SCRIPT = REPO_ROOT / "scripts" / "install_hooks.py"
SECRET_SCAN_SCRIPT = REPO_ROOT / "scripts" / "secret_scan.py"
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REV_WITH_COMMENT_RE = re.compile(r"^\s*rev:\s*([0-9a-f]{40})\s+#\s*v\d+(?:\.\d+)+\s*$")
THIRD_PARTY_REPO_RE = re.compile(r"^\s*-\s*repo:\s*(https?://\S+)\s*$")

MUTATING_BUILTIN_IDS = frozenset(
    {
        "end-of-file-fixer",
        "fix-byte-order-marker",
        "mixed-line-ending",
        "trailing-whitespace",
    },
)

REQUIRED_REPORT_HOOK_IDS = (
    "gitleaks",
    "detect-private-key",
    "staged-secret-scan",
    "check-added-large-files",
    "check-case-conflict",
    "check-executables-have-shebangs",
    "check-json",
    "check-jsonc",
    "check-merge-conflict",
    "check-shebang-scripts-are-executable",
    "check-toml",
    "check-yaml",
    "py-lint",
    "py-typecheck",
    "boundaries",
    "toml-check",
    "spec-gate",
    "editorconfig-checker",
    "markdownlint-cli2",
    "typos",
    "verify-lychee",
    "lychee",
    "shellcheck",
    "actionlint",
    "hadolint",
)


def _load_install_hooks_module() -> ModuleType:
    """Load `scripts/install_hooks.py` as a module without mutating `sys.path`.

    Returns:
        Loaded `install_hooks` module object.
    """
    spec = importlib.util.spec_from_file_location("install_hooks", INSTALL_HOOKS_SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register before exec_module so dataclasses/typing resolve postponed annotations cleanly.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build an isolated environment without ambient Git config or virtualenv leakage.

    Returns:
        Sanitized environment dictionary for child processes.
    """
    env = isolated_git_env(extra, strip_virtual_env=True)
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    venv_bin = Path(sys.executable).parent.resolve()
    path_entries = [
        entry
        for entry in env.get("PATH", "").split(os.pathsep)
        if entry and Path(entry).resolve() != venv_bin
    ]
    env["PATH"] = os.pathsep.join(path_entries)
    if extra is not None and "PATH" in extra:
        env["PATH"] = extra["PATH"]
    return env


def _require_bin(name: str) -> str:
    """Resolve a required executable on PATH.

    Returns:
        Absolute path to the requested executable.
    """
    resolved = shutil.which(name)
    assert resolved is not None, f"{name} executable not found on PATH"
    return resolved


def _just_bin() -> str:
    """Resolve `just` from `JUST_EXECUTABLE`, PATH, or `~/.local/bin`.

    Returns:
        Absolute path to `just`.
    """
    explicit = os.environ.get("JUST_EXECUTABLE")
    if explicit:
        resolved_explicit = shutil.which(explicit)
        if resolved_explicit is not None:
            return resolved_explicit
    search_path = os.pathsep.join(
        part for part in (os.environ.get("PATH", ""), str(Path.home() / ".local" / "bin")) if part
    )
    resolved = shutil.which("just", path=search_path)
    assert resolved is not None, "just executable not found on PATH or in ~/.local/bin"
    return resolved


def _prek_bin() -> Path:
    """Locate the installed `prek` binary beside the active test interpreter.

    Returns:
        Path to the `prek` executable.
    """
    candidate = Path(sys.executable).parent / "prek"
    assert candidate.is_file(), f"prek not found beside {sys.executable}"
    return candidate


async def _run_proc(
    cmd: list[str],
    *,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> ProcessResult:
    """Run a child process via anyio with clean isolated environment.

    Returns:
        Decoded process returncode, stdout, and stderr.
    """
    proc = await anyio.run_process(
        cmd,
        cwd=cwd,
        env=_clean_env(extra_env),
        check=False,
    )
    return ProcessResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


async def _run_git_clean(
    cwd: Path,
    *args: str,
    check_ok: bool = True,
    extra_env: dict[str, str] | None = None,
) -> ProcessResult:
    """Run Git with both Git and virtualenv isolation matching hook execution.

    Returns:
        Decoded process returncode, stdout, and stderr.
    """
    result = await _run_proc([git_bin(), *args], cwd=cwd, extra_env=extra_env)
    if check_ok:
        assert result.returncode == 0, (
            f"git {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
        )
    return result


async def _provision_worktree_venv(
    worktree: Path,
    *,
    include_runtime_tools: bool = False,
) -> None:
    """Create a per-worktree `.venv` containing `prek` (or full dev tools) offline."""
    if include_runtime_tools:
        result = await _run_proc(
            [_require_bin("uv"), "sync", "--locked", "--offline", "--quiet"],
            cwd=worktree,
            extra_env={"UV_PROJECT_ENVIRONMENT": str(worktree / ".venv")},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return

    result = await _run_proc(
        [
            _require_bin("uv"),
            "venv",
            "--offline",
            "--no-python-downloads",
            "--quiet",
            "--python",
            sys.executable,
            ".venv",
        ],
        cwd=worktree,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (worktree / ".venv" / "bin" / "prek").symlink_to(_prek_bin())


async def _init_hook_test_repo(repo: Path, config_yaml: str | None) -> Path:
    """Initialize a temporary git repo suitable for offline `prek` hook tests.

    Returns:
        Path to the initialized repository root.
    """
    await anyio.Path(repo).mkdir(parents=True, exist_ok=True)
    await _run_git_clean(repo, "init")
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "hook-test"\nversion = "0.0.0"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    files_to_add = [".gitignore", "pyproject.toml", "uv.lock"]
    if config_yaml is not None:
        (repo / ".pre-commit-config.yaml").write_text(config_yaml, encoding="utf-8")
        files_to_add.append(".pre-commit-config.yaml")
    await _run_git_clean(repo, "add", *files_to_add)
    await _run_git_clean(repo, "commit", "-m", "initial")
    return repo


async def _init_full_repo_for_gate(repo: Path) -> Path:
    """Copy the repository gate files into a temporary git repo with an offline `.venv`.

    Returns:
        Path to the temporary repository root.
    """
    await anyio.Path(repo).mkdir(parents=True, exist_ok=True)
    await _run_git_clean(repo, "init")
    for rel in (
        ".dockerignore",
        ".editorconfig",
        ".gitignore",
        ".markdownlint-cli2.jsonc",
        ".pre-commit-config.yaml",
        ".pre-commit-fix.yaml",
        ".python-version",
        "Dockerfile",
        "Justfile",
        "LICENSE",
        "_typos.toml",
        "lychee.toml",
        "mypy.ini",
        "pyproject.toml",
        "pytest.ini",
        "ruff.toml",
        "tach.toml",
        "taplo.toml",
        "uv.lock",
    ):
        (repo / rel).write_bytes((REPO_ROOT / rel).read_bytes())
    (repo / "README.md").write_text("# transect-firth\n", encoding="utf-8")
    for folder in ("src", "scripts"):
        shutil.copytree(REPO_ROOT / folder, repo / folder)
    shutil.copytree(REPO_ROOT / "docs" / "specs", repo / "docs" / "specs")
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_smoke.py").write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Minimal smoke test."""\n\n\n'
        "def test_ok() -> None:\n"
        '    """Pass trivially."""\n'
        "    assert True\n",
        encoding="utf-8",
    )
    await _provision_worktree_venv(repo, include_runtime_tools=True)
    await _run_git_clean(repo, "add", "-A")
    await _run_git_clean(repo, "commit", "--no-verify", "-m", "initial")
    return repo


def _build_lychee_tarball(target: str, binary_bytes: bytes) -> bytes:
    """Build an in-memory `.tar.gz` matching upstream lychee release archive layout.

    Returns:
        Gzip-compressed tar archive bytes.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name=f"lychee-{target}/lychee")
        info.size = len(binary_bytes)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(binary_bytes))
    return buf.getvalue()


def _build_taplo_gzip(binary_bytes: bytes) -> bytes:
    """Build an in-memory `.gz` matching upstream taplo CLI release archive layout.

    Returns:
        Gzip-compressed payload bytes.
    """
    return gzip.compress(binary_bytes, mtime=0)


class _FakeHttpResponse:
    """Small hand-written HTTPS stream fake implementing `HttpStreamResponse`."""

    def __init__(self, final_url: str, body: bytes) -> None:
        self._final_url = final_url
        self._stream = io.BytesIO(body)

    def geturl(self) -> str:
        """Return the final URL after simulated redirects.

        Returns:
            Final URL string.
        """
        return self._final_url

    def read(self, size: int = -1, /) -> bytes:
        """Read bytes from the in-memory response body.

        Returns:
            Next chunk of response bytes.
        """
        return self._stream.read(size)

    def __enter__(self) -> Self:
        """Enter the response context.

        Returns:
            This response object.
        """
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> None:
        """Close the underlying in-memory stream."""
        self._stream.close()


class _FakeHttpsOpener:
    """Small hand-written URL opener fake recording requests without network I/O."""

    def __init__(self, body: bytes, *, final_url: str | None = None) -> None:
        self._body = body
        self._final_url = final_url
        self.requests: list[urllib.request.Request] = []

    def open(
        self,
        request: urllib.request.Request,
        *,
        timeout: float,
    ) -> _FakeHttpResponse:
        """Record the request and return a fake stream response.

        Returns:
            Fake stream response containing the configured payload bytes.
        """
        assert timeout > 0
        self.requests.append(request)
        resolved_url = self._final_url if self._final_url is not None else request.full_url
        return _FakeHttpResponse(resolved_url, self._body)


class _TimeoutHttpsOpener:
    """Small hand-written URL opener fake raising `TimeoutError` during download."""

    def __init__(self) -> None:
        self.calls = 0

    def open(
        self,
        request: urllib.request.Request,
        *,
        timeout: float,
    ) -> _FakeHttpResponse:
        """Simulate a network timeout during HTTPS download.

        Raises:
            TimeoutError: Always raised to test error wrapping.
        """
        assert request.full_url.startswith("https://")
        assert timeout > 0
        self.calls += 1
        msg = "simulated download timeout"
        raise TimeoutError(msg)


def _make_fake_github_token(parts: tuple[str, ...]) -> tuple[str, str]:
    """Assemble a synthetic GitHub PAT at runtime so test source never embeds a literal token.

    Returns:
        Tuple of `(full_token, body)`.
    """
    body = "".join(parts)
    return ("gh" + "p_" + body, body)


@pytest.mark.parametrize("filename", [".pre-commit-config.yaml", ".pre-commit-fix.yaml"])
def test_third_party_hooks_are_pinned_to_commit_shas(filename: str) -> None:
    """Every third-party hook repo in prek configs uses a 40-hex SHA and `# vX.Y.Z` comment."""
    lines = (REPO_ROOT / filename).read_text(encoding="utf-8").splitlines()
    found_repos = 0
    for idx, line in enumerate(lines):
        repo_match = THIRD_PARTY_REPO_RE.match(line)
        if repo_match is None:
            continue
        found_repos += 1
        assert idx + 1 < len(lines), f"missing rev after {repo_match.group(1)}"
        rev_match = REV_WITH_COMMENT_RE.match(lines[idx + 1])
        assert rev_match is not None, (
            f"expected 40-hex rev with `# vX.Y.Z` comment after {repo_match.group(1)}, "
            f"got: {lines[idx + 1]!r}"
        )
        assert COMMIT_SHA_RE.match(rev_match.group(1))
    assert found_repos > 0


def test_check_config_ordering_fail_fast_and_text_configs() -> None:
    """Check config fails fast, runs secret scanning first, and preserves all required hooks."""
    raw_lines = (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8").splitlines()
    non_comment_lines = [line for line in raw_lines if not line.lstrip().startswith("#")]
    text = "\n".join(non_comment_lines)

    assert "fail_fast: true" in text
    for excluded in (r"\.git/", r"\.venv/", "ai_tmp/", "build/", "dist/", r"uv\.lock$"):
        assert excluded in text
    for hook_id in MUTATING_BUILTIN_IDS:
        assert f"id: {hook_id}" not in text
    for required_id in REQUIRED_REPORT_HOOK_IDS:
        assert f"id: {required_id}" in text

    assert "--write-changes" not in text
    assert "args: [--force-exclude]" in text
    assert "args: [--maxkb=768, --enforce-all]" in text
    assert "args: [--assume-in-merge]" in text
    assert "env -u GITLEAKS_CONFIG -u GITLEAKS_CONFIG_TOML" in text
    assert "--gitleaks-ignore-path /dev/null" in text
    assert "--ignore-gitleaks-allow" in text
    assert r"files: ^(.*\.pyi?|ruff\.toml|scripts/ruff\.toml)$" in text
    assert r"files: ^(.*\.pyi?|mypy\.ini)$" in text
    assert (
        r"files: ^(.*\.py[iw]?|(.*/)?(tach(\.domain)?\.(toml|ya?ml)|"
        r"\.tach\.toml|pyproject\.toml|requirements[^/]*\.txt))$"
    ) in text
    assert r"files: ^\.github/workflows/.*\.ya?ml$" in text

    # gitleaks must not filter to `types: [text]` (NUL-byte files must still be scanned).
    gitleaks_slice = text[text.index("id: gitleaks") : text.index("repo: builtin")]
    assert "types: [text]" not in gitleaks_slice

    # Secret scans must run before source-printing hooks and verify-lychee before lychee.
    assert text.index("id: gitleaks") < text.index("id: detect-private-key")
    assert text.index("id: detect-private-key") < text.index("id: staged-secret-scan")
    assert text.index("id: staged-secret-scan") < text.index("id: check-added-large-files")
    assert text.index("id: staged-secret-scan") < text.index("id: py-lint")
    assert text.index("id: staged-secret-scan") < text.index("id: boundaries")
    assert text.index("id: staged-secret-scan") < text.index("id: spec-gate")
    assert text.index("id: staged-secret-scan") < text.index("id: typos")
    assert text.index("id: staged-secret-scan") < text.index("id: hadolint")
    assert text.index("id: verify-lychee") < text.index("id: lychee")

    # HOOK_COMMAND clears env overrides and scopes commit hooks to staged inputs.
    mod = _load_install_hooks_module()
    for token in (
        "-u VIRTUAL_ENV",
        "-u UV_PROJECT_ENVIRONMENT",
        "-u PYTHONPATH",
        "-u PYTHONSTARTUP",
        "-u GITLEAKS_CONFIG",
        "-u GITLEAKS_CONFIG_TOML",
        "TRANSECT_FIRTH_HOOK_SCOPE=staged",
    ):
        assert token in mod.HOOK_COMMAND

    # taplo.toml stays verbatim; Justfile uses explicit --config and check_toml.py.
    taplo_text = (REPO_ROOT / "taplo.toml").read_text(encoding="utf-8")
    assert "[schema]" not in taplo_text
    just_text = (REPO_ROOT / "Justfile").read_text(encoding="utf-8")
    assert "scripts/check_toml.py" in just_text
    assert "scripts/check_toml.py --format" in just_text
    assert "scripts/install_hooks.py --verify-hadolint" in just_text
    assert "prek run --config .pre-commit-config.yaml --all-files" in just_text

    # markdownlint omits globs; lychee disables caching.
    assert '"globs"' not in (REPO_ROOT / ".markdownlint-cli2.jsonc").read_text(encoding="utf-8")
    assert "cache = false" in (REPO_ROOT / "lychee.toml").read_text(encoding="utf-8")

    fix_text = (REPO_ROOT / ".pre-commit-fix.yaml").read_text(encoding="utf-8")
    for repair_id in (
        "end-of-file-fixer",
        "mixed-line-ending",
        "trailing-whitespace",
        "markdownlint-cli2",
    ):
        assert f"id: {repair_id}" in fix_text


def test_parse_lychee_pin_matches_repo_config_and_ignores_comments(tmp_path: Path) -> None:
    """`parse_lychee_pin` validates `.pre-commit-config.yaml` and ignores commented versions."""
    mod = _load_install_hooks_module()
    rev, version = mod.parse_lychee_pin(REPO_ROOT / ".pre-commit-config.yaml")
    assert COMMIT_SHA_RE.match(rev)
    assert re.match(r"^[0-9]+\.[0-9]+\.[0-9]+$", version)

    commented_cfg = tmp_path / ".pre-commit-config.yaml"
    commented_cfg.write_text(
        "# LYCHEE_VERSION=9.9.9 in a comment must be ignored\n"
        "repos:\n"
        "  - repo: https://github.com/lycheeverse/lychee\n"
        "    rev: 2bba271688c1abb1503097a064e6c3bc1d1b6a9b # v0.24.2\n"
        "    hooks:\n"
        "      - id: lychee\n"
        "        # LYCHEE_VERSION=8.8.8 also ignored\n"
        "        args:\n"
        "          # comment before first arg\n"
        "          - LYCHEE_VERSION=0.24.2\n"
        "          - --offline\n",
        encoding="utf-8",
    )
    assert mod.parse_lychee_pin(commented_cfg) == (
        "2bba271688c1abb1503097a064e6c3bc1d1b6a9b",
        "0.24.2",
    )


@pytest.mark.parametrize(
    ("rev_comment", "args_yaml", "expected_match"),
    [
        ("# v0.24.2", "        args: [LYCHEE_VERSION=0.25.0, --offline]\n", "must match"),
        (
            "# lychee-v0.24.2",
            "        args: [LYCHEE_VERSION=0.24.2, --offline]\n",
            "expected 40-hex rev with `# vX.Y.Z`",
        ),
        (
            "# v0.24.2",
            "        args: [--offline, LYCHEE_VERSION=0.24.2]\n",
            "first lychee argument",
        ),
        (
            "# v0.24.2",
            "        args: [LYCHEE_VERSION=0.24.2., --offline]\n",
            "first lychee argument",
        ),
        (
            "# v0.24.2",
            "        # LYCHEE_VERSION=0.24.2 only in comment\n        args: [--offline]\n",
            "first lychee argument",
        ),
    ],
)
def test_parse_lychee_pin_rejects_invalid_comment_position_or_version(
    tmp_path: Path,
    rev_comment: str,
    args_yaml: str,
    expected_match: str,
) -> None:
    """`parse_lychee_pin` enforces `# vX.Y.Z`, valid version syntax, and first-arg position."""
    mod = _load_install_hooks_module()
    bad_config = tmp_path / ".pre-commit-config.yaml"
    bad_config.write_text(
        "repos:\n"
        "  - repo: https://github.com/lycheeverse/lychee\n"
        f"    rev: 2bba271688c1abb1503097a064e6c3bc1d1b6a9b {rev_comment}\n"
        "    hooks:\n"
        "      - id: lychee\n"
        f"{args_yaml}",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match=expected_match):
        mod.parse_lychee_pin(bad_config)


def test_find_and_verify_warmed_lychee_binary(tmp_path: Path) -> None:
    """Binary verification checks existence, executable bit, and exact SHA-256 digest."""
    mod = _load_install_hooks_module()
    rev = "2bba271688c1abb1503097a064e6c3bc1d1b6a9b"
    version = "0.24.2"

    repo_dir = tmp_path / "repos" / "abc123"
    bin_dir = repo_dir / ".cargo" / "bin"
    bin_dir.mkdir(parents=True)
    (repo_dir / ".prek-repo.json").write_text(
        json.dumps({"repo": "https://github.com/lycheeverse/lychee", "rev": rev}),
        encoding="utf-8",
    )
    binary = bin_dir / f"lychee-{version}"
    payload = b"#!/bin/sh\necho lychee\n"
    expected_digest = hashlib.sha256(payload).hexdigest()

    with pytest.raises(RuntimeError, match="missing"):
        mod.verify_lychee_binary(tmp_path, rev, version, expected_sha256=expected_digest)

    binary.write_bytes(payload)
    assert mod.find_warmed_lychee_binary(tmp_path, rev, version) is None
    with pytest.raises(RuntimeError, match="missing"):
        mod.verify_lychee_binary(tmp_path, rev, version, expected_sha256=expected_digest)

    binary.chmod(0o755)
    assert mod.find_warmed_lychee_binary(tmp_path, rev, version) == binary
    assert (
        mod.verify_lychee_binary(tmp_path, rev, version, expected_sha256=expected_digest) == binary
    )

    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        mod.verify_lychee_binary(tmp_path, rev, version, expected_sha256="0" * 64)


@pytest.mark.anyio
async def test_install_hooks_strips_tokens_and_env_from_prek_subprocesses(tmp_path: Path) -> None:
    """`install_hooks.py` never passes GitHub tokens or foreign venv/git overrides to `prek`."""
    install_text = INSTALL_HOOKS_SCRIPT.read_text(encoding="utf-8")
    assert "cargo-binstall" not in install_text
    assert "curl" not in install_text

    dumped = tmp_path / "prek-env.json"
    fake_venv = tmp_path / "fake-venv"
    venv_proc = await _run_proc(
        [
            _require_bin("uv"),
            "venv",
            "--offline",
            "--no-python-downloads",
            "--quiet",
            "--python",
            sys.executable,
            str(fake_venv),
        ],
        cwd=tmp_path,
    )
    assert venv_proc.returncode == 0, venv_proc.stdout + venv_proc.stderr

    helper_script = tmp_path / "record_prek.py"
    helper_script.write_text(
        "import json, os\n"
        f"open({str(dumped)!r}, 'w', encoding='utf-8').write(json.dumps(dict(os.environ)))\n"
        f"print({str(tmp_path / 'cache')!r})\n",
        encoding="utf-8",
    )
    fake_prek = fake_venv / "bin" / "prek"
    fake_prek.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(helper_script))}\n",
        encoding="utf-8",
    )
    fake_prek.chmod(0o755)

    proc = await _run_proc(
        [str(fake_venv / "bin" / "python"), str(INSTALL_HOOKS_SCRIPT), "--verify-taplo"],
        cwd=REPO_ROOT,
        extra_env={
            "GITHUB_TOKEN": "ghs_secret_do_not_send",
            "GH_TOKEN": "ghp_secret_do_not_send",
            "VIRTUAL_ENV": "/foreign/.venv",
            "UV_PROJECT_ENVIRONMENT": "/foreign/.venv",
            "PYTHONPATH": "/foreign/pypath",
            "PYTHONSTARTUP": "/foreign/startup.py",
        },
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert dumped.is_file(), proc.stdout + proc.stderr
    recorded: dict[str, str] = json.loads(dumped.read_text(encoding="utf-8"))
    for forbidden in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "VIRTUAL_ENV",
        "UV_PROJECT_ENVIRONMENT",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "GIT_DIR",
    ):
        assert forbidden not in recorded


def test_provision_rejects_non_https_downgrades_and_network_timeouts(tmp_path: Path) -> None:
    """Release provisioning rejects non-HTTPS URLs/redirects and wraps timeouts cleanly."""
    mod = _load_install_hooks_module()
    binary_bytes = b"#!/bin/sh\necho lychee-test\n"
    tar_bytes = _build_lychee_tarball("test-target", binary_bytes)
    good_asset = mod.LycheeReleaseAsset(
        target="test-target",
        archive_sha256=hashlib.sha256(tar_bytes).hexdigest(),
        binary_sha256=hashlib.sha256(binary_bytes).hexdigest(),
    )
    dest = tmp_path / "lychee"
    opener = _FakeHttpsOpener(tar_bytes)

    with pytest.raises(RuntimeError, match="unsupported download URL scheme"):
        mod.provision_lychee_from_url(
            "http://github.com/lycheeverse/lychee/releases/download/lychee.tar.gz",
            dest,
            good_asset,
            opener=opener,
        )
    assert opener.requests == []

    downgrade_opener = _FakeHttpsOpener(
        tar_bytes,
        final_url="http://downgraded.example/lychee.tar.gz",
    )
    with pytest.raises(RuntimeError, match="non-HTTPS URL"):
        mod.provision_lychee_from_url(
            "https://github.com/lycheeverse/lychee/releases/download/lychee.tar.gz",
            dest,
            good_asset,
            opener=downgrade_opener,
        )
    assert not dest.exists()

    with pytest.raises(RuntimeError, match="failed to download"):
        mod.provision_lychee_from_url(
            "https://github.com/lycheeverse/lychee/releases/download/lychee.tar.gz",
            dest,
            good_asset,
            opener=_TimeoutHttpsOpener(),
        )
    assert not dest.exists()


def test_warm_lychee_verifies_archive_and_binary_digests(tmp_path: Path) -> None:
    """`warm_lychee` rejects archive/binary digest mismatches and installs atomically on match."""
    mod = _load_install_hooks_module()
    target = "test-target"
    binary_bytes = b"#!/bin/sh\necho lychee-test\n"
    tar_bytes = _build_lychee_tarball(target, binary_bytes)
    good_asset = mod.LycheeReleaseAsset(
        target=target,
        archive_sha256=hashlib.sha256(tar_bytes).hexdigest(),
        binary_sha256=hashlib.sha256(binary_bytes).hexdigest(),
    )

    cache_dir = tmp_path / "cache"
    repo_dir = cache_dir / "repos" / "lychee-repo"
    repo_dir.mkdir(parents=True)
    rev, version = mod.parse_lychee_pin(REPO_ROOT / ".pre-commit-config.yaml")
    (repo_dir / ".prek-repo.json").write_text(
        json.dumps({"repo": "https://github.com/lycheeverse/lychee", "rev": rev}),
        encoding="utf-8",
    )

    dest = repo_dir / ".cargo" / "bin" / f"lychee-{version}"
    url = (
        f"https://github.com/lycheeverse/lychee/releases/download/"
        f"lychee-v{version}/lychee-{target}.tar.gz"
    )
    opener = _FakeHttpsOpener(tar_bytes)

    with pytest.raises(RuntimeError, match="archive SHA-256 mismatch"):
        mod.provision_lychee_from_url(
            url,
            dest,
            mod.LycheeReleaseAsset(
                target=target,
                archive_sha256="0" * 64,
                binary_sha256=good_asset.binary_sha256,
            ),
            opener=opener,
        )
    assert not dest.exists()

    with pytest.raises(RuntimeError, match="binary SHA-256 mismatch"):
        mod.provision_lychee_from_url(
            url,
            dest,
            mod.LycheeReleaseAsset(
                target=target,
                archive_sha256=good_asset.archive_sha256,
                binary_sha256="f" * 64,
            ),
            opener=opener,
        )
    assert not dest.exists()

    installed = mod.warm_lychee(
        REPO_ROOT,
        cache_dir,
        download_url=url,
        asset=good_asset,
        opener=opener,
    )
    assert installed == dest
    assert dest.read_bytes() == binary_bytes
    assert os.access(dest, os.X_OK)
    expected_downloads = 3
    assert len(opener.requests) == expected_downloads
    for req in opener.requests:
        assert "authorization" not in {k.lower() for k, _ in req.header_items()}


def test_warm_and_verify_taplo_digests_and_corrupt_archive(tmp_path: Path) -> None:
    """`warm_taplo` verifies gzip and binary SHA-256 digests and wraps corrupt gzip errors."""
    mod = _load_install_hooks_module()
    binary_bytes = b"#!/bin/sh\necho taplo-test\n"
    gz_bytes = _build_taplo_gzip(binary_bytes)
    good_asset = mod.TaploReleaseAsset(
        asset_name="taplo-test.gz",
        archive_sha256=hashlib.sha256(gz_bytes).hexdigest(),
        binary_sha256=hashlib.sha256(binary_bytes).hexdigest(),
    )

    cache_dir = tmp_path / "cache"
    dest = cache_dir / "tools" / "taplo" / mod.TAPLO_VERSION / "taplo"
    url = f"https://github.com/tamasfe/taplo/releases/download/{mod.TAPLO_VERSION}/taplo-test.gz"

    # Corrupt gzip payload with matching archive hash fails cleanly with RuntimeError.
    corrupt_gz = b"not-a-valid-gzip-stream"
    corrupt_asset = mod.TaploReleaseAsset(
        asset_name="taplo-test.gz",
        archive_sha256=hashlib.sha256(corrupt_gz).hexdigest(),
        binary_sha256=good_asset.binary_sha256,
    )
    with pytest.raises(RuntimeError, match="failed to decompress taplo archive"):
        mod.provision_taplo_from_url(url, dest, corrupt_asset, opener=_FakeHttpsOpener(corrupt_gz))
    assert not dest.exists()

    opener = _FakeHttpsOpener(gz_bytes)
    with pytest.raises(RuntimeError, match="taplo archive SHA-256 mismatch"):
        mod.provision_taplo_from_url(
            url,
            dest,
            mod.TaploReleaseAsset(
                asset_name="taplo-test.gz",
                archive_sha256="0" * 64,
                binary_sha256=good_asset.binary_sha256,
            ),
            opener=opener,
        )
    assert not dest.exists()

    with pytest.raises(RuntimeError, match="taplo binary SHA-256 mismatch"):
        mod.provision_taplo_from_url(
            url,
            dest,
            mod.TaploReleaseAsset(
                asset_name="taplo-test.gz",
                archive_sha256=good_asset.archive_sha256,
                binary_sha256="f" * 64,
            ),
            opener=opener,
        )
    assert not dest.exists()

    installed = mod.warm_taplo(cache_dir, download_url=url, asset=good_asset, opener=opener)
    assert installed == dest
    assert dest.read_bytes() == binary_bytes
    assert os.access(dest, os.X_OK)
    assert mod.verify_taplo_binary(cache_dir, expected_sha256=good_asset.binary_sha256) == dest
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        mod.verify_taplo_binary(cache_dir, expected_sha256="0" * 64)


@pytest.mark.anyio
async def test_verify_taplo_cli_fails_closed_when_missing_or_tampered(tmp_path: Path) -> None:
    """`--verify-taplo` and `check_toml.py` fail closed when taplo is missing or altered."""
    empty_cache = tmp_path / "empty-prek-cache"
    empty_cache.mkdir()

    taplo_missing = await _run_proc(
        [sys.executable, str(CHECK_TOML_SCRIPT), "--cwd", str(REPO_ROOT)],
        cwd=REPO_ROOT,
        extra_env={"PREK_HOME": str(empty_cache)},
    )
    assert taplo_missing.returncode == 1
    assert "missing verified taplo" in (taplo_missing.stdout + taplo_missing.stderr).lower()

    mod = _load_install_hooks_module()
    taplo_dir = empty_cache / "tools" / "taplo" / mod.TAPLO_VERSION
    taplo_dir.mkdir(parents=True)
    bogus_taplo = taplo_dir / "taplo"
    bogus_taplo.write_text("#!/bin/sh\necho bogus\n", encoding="utf-8")
    bogus_taplo.chmod(0o755)

    taplo_bad = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--verify-taplo"],
        cwd=REPO_ROOT,
        extra_env={"PREK_HOME": str(empty_cache)},
    )
    assert taplo_bad.returncode == 1
    assert "sha-256 mismatch" in (taplo_bad.stdout + taplo_bad.stderr).lower()


@pytest.mark.anyio
async def test_verify_lychee_cli_fails_closed_when_missing_or_tampered(tmp_path: Path) -> None:
    """`--verify-lychee` and `verify-lychee` fail closed when lychee is missing or altered."""
    empty_cache = tmp_path / "empty-prek-cache"
    empty_cache.mkdir()
    lychee_missing = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--verify-lychee"],
        cwd=REPO_ROOT,
        extra_env={"PREK_HOME": str(empty_cache)},
    )
    assert lychee_missing.returncode == 1
    assert "missing verified lychee" in (lychee_missing.stdout + lychee_missing.stderr).lower()

    mod = _load_install_hooks_module()
    rev, version = mod.parse_lychee_pin(REPO_ROOT / ".pre-commit-config.yaml")
    repo_dir = empty_cache / "repos" / "fake-lychee"
    bin_dir = repo_dir / ".cargo" / "bin"
    bin_dir.mkdir(parents=True)
    (repo_dir / ".prek-repo.json").write_text(
        json.dumps({"repo": "https://github.com/lycheeverse/lychee", "rev": rev}),
        encoding="utf-8",
    )
    bogus = bin_dir / f"lychee-{version}"
    bogus.write_text("#!/bin/sh\necho bogus\n", encoding="utf-8")
    bogus.chmod(0o755)

    marker = tmp_path / "upstream_ran"
    mini_cfg = (
        "fail_fast: true\n"
        "repos:\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: verify-lychee\n"
        "        name: verify lychee binary\n"
        '        entry: sh -c \'cd "$1" && exec "$2" "$3" --verify-lychee\' -- '
        f'"{REPO_ROOT}" "{sys.executable}" "{INSTALL_HOOKS_SCRIPT}"\n'
        "        language: system\n"
        "        pass_filenames: false\n"
        "      - id: lychee\n"
        "        name: lychee sentinel\n"
        f'        entry: sh -c "touch {marker}"\n'
        "        language: system\n"
        "        pass_filenames: false\n"
    )
    mini_repo = await _init_hook_test_repo(tmp_path / "mini-repo", mini_cfg)
    (mini_repo / "README.md").write_text("# Hi\n", encoding="utf-8")
    await _run_git_clean(mini_repo, "add", "README.md")
    await _run_git_clean(mini_repo, "commit", "--no-verify", "-m", "readme")
    hook_proc = await _run_proc(
        [str(_prek_bin()), "run", "--all-files"],
        cwd=mini_repo,
        extra_env={"PREK_HOME": str(empty_cache), "UV_OFFLINE": "1"},
    )
    assert hook_proc.returncode != 0
    assert "sha-256 mismatch" in (hook_proc.stdout + hook_proc.stderr).lower()
    assert not marker.exists()


@pytest.mark.anyio
async def test_install_hooks_prepares_before_installing_and_refuses_foreign_hooks(
    tmp_path: Path,
) -> None:
    """Failed prepare leaves git hooks untouched, and foreign hooks are never clobbered."""
    # 1. Failed preparation must not install the git hook.
    repo_prep_fail = await _init_hook_test_repo(
        tmp_path / "prep-fail",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    await _provision_worktree_venv(repo_prep_fail)
    bad_cfg = (
        "repos:\n"
        "  - repo: https://127.0.0.1:1/nonexistent/hook\n"
        "    rev: " + ("a" * 40) + " # v0.0.1\n"
        "    hooks:\n"
        "      - id: noop\n"
    )
    (repo_prep_fail / ".pre-commit-config.yaml").write_text(bad_cfg, encoding="utf-8")
    prep_fail = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT)],
        cwd=repo_prep_fail,
        extra_env={"PREK_HOME": str(tmp_path / "isolated-prek-home")},
    )
    assert prep_fail.returncode != 0
    assert "prek" not in (repo_prep_fail / ".git" / "config").read_text(encoding="utf-8")
    assert not (repo_prep_fail / ".git" / "hooks" / "pre-commit").exists()

    # 2. Foreign .git/hooks/pre-commit script must not be overwritten or moved to .legacy.
    repo_foreign_script = await _init_hook_test_repo(tmp_path / "foreign-script", "repos: []\n")
    await _provision_worktree_venv(repo_foreign_script)
    foreign_hook = repo_foreign_script / ".git" / "hooks" / "pre-commit"
    foreign_body = "#!/bin/sh\necho custom-foreign-hook\nexit 0\n"
    foreign_hook.write_text(foreign_body, encoding="utf-8")
    foreign_hook.chmod(0o755)
    proc_script = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--skip-prepare"],
        cwd=repo_foreign_script,
    )
    assert proc_script.returncode != 0
    assert "foreign" in (proc_script.stdout + proc_script.stderr).lower()
    assert foreign_hook.read_text(encoding="utf-8") == foreign_body
    assert not (repo_foreign_script / ".git" / "hooks" / "pre-commit.legacy").exists()
    assert "prek" not in (repo_foreign_script / ".git" / "config").read_text(encoding="utf-8")

    # 3. Foreign --git-dir shim hook must not be clobbered either.
    shim_dir = tmp_path / "foreign-shim-dir"
    (shim_dir / "hooks").mkdir(parents=True)
    shim_foreign = shim_dir / "hooks" / "pre-commit"
    shim_foreign.write_text(foreign_body, encoding="utf-8")
    shim_foreign.chmod(0o755)
    proc_shim = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--skip-prepare", "--git-dir", str(shim_dir)],
        cwd=repo_foreign_script,
    )
    assert proc_shim.returncode != 0
    assert shim_foreign.read_text(encoding="utf-8") == foreign_body
    assert not (shim_dir / "hooks" / "pre-commit.legacy").exists()

    # 4. Foreign Git hook config or core.hooksPath must not be overridden.
    repo_foreign_cfg = await _init_hook_test_repo(tmp_path / "foreign-cfg", "repos: []\n")
    await _provision_worktree_venv(repo_foreign_cfg)
    await _run_git_clean(repo_foreign_cfg, "config", "--local", "hook.custom.event", "pre-commit")
    await _run_git_clean(repo_foreign_cfg, "config", "--local", "hook.custom.command", "true")
    proc_cfg = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--skip-prepare"],
        cwd=repo_foreign_cfg,
    )
    assert proc_cfg.returncode != 0
    assert "prek" not in (repo_foreign_cfg / ".git" / "config").read_text(encoding="utf-8")

    repo_hooks_path = await _init_hook_test_repo(tmp_path / "foreign-hooks-path", "repos: []\n")
    await _provision_worktree_venv(repo_hooks_path)
    await _run_git_clean(
        repo_hooks_path,
        "config",
        "--local",
        "core.hooksPath",
        ".custom-hooks",
    )
    proc_hp = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--skip-prepare"],
        cwd=repo_hooks_path,
    )
    assert proc_hp.returncode != 0
    assert "core.hooksPath" in (proc_hp.stdout + proc_hp.stderr)


@pytest.mark.anyio
async def test_install_hooks_migrates_stale_prek_shim_and_refuses_hijacked_config(
    tmp_path: Path,
) -> None:
    """Stale `prek` shims migrate cleanly; custom `hook.prek-managed-pre-commit.command` fails."""
    mod = _load_install_hooks_module()
    builtin_cfg = "repos:\n  - repo: builtin\n    hooks:\n      - id: check-yaml\n"
    repo = await _init_hook_test_repo(tmp_path / "migrate-repo", builtin_cfg)
    await _provision_worktree_venv(repo)

    # Seed a stale prek-marked shim embedding a worktree `.venv` path.
    stale_shim = repo / ".git" / "hooks" / "pre-commit"
    stale_shim.write_text(
        "#!/bin/sh\n"
        "# File generated by prek: https://github.com/j178/prek\n"
        "# ID: 182c10f181da4464a3eec51b83331688\n"
        'exec /stale/worktree/.venv/bin/prek hook-impl --hook-type=pre-commit -- "$@"\n',
        encoding="utf-8",
    )
    stale_shim.chmod(0o755)

    proc = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--skip-prepare"],
        cwd=repo,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    installed = mod.inspect_installed_hook(git_bin(), repo)
    assert ".venv" not in installed.content
    if installed.mode == "config":
        assert not stale_shim.exists()
    else:
        assert stale_shim.is_file()

    # A non-prek command stored under `hook.prek-managed-pre-commit.command` is refused.
    repo_hijacked = await _init_hook_test_repo(tmp_path / "hijacked-cfg", "repos: []\n")
    await _provision_worktree_venv(repo_hijacked)
    await _run_git_clean(
        repo_hijacked,
        "config",
        "--local",
        "hook.prek-managed-pre-commit.event",
        "pre-commit",
    )
    await _run_git_clean(
        repo_hijacked,
        "config",
        "--local",
        "hook.prek-managed-pre-commit.command",
        "echo custom-not-prek",
    )
    proc_hijack = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--skip-prepare"],
        cwd=repo_hijacked,
    )
    assert proc_hijack.returncode != 0
    assert "foreign command" in (proc_hijack.stdout + proc_hijack.stderr).lower()


def _make_pre_254_git_env(wrapper_dir: Path) -> dict[str, str]:
    """Build a clean environment whose `git --version` reports Git 2.50.1 (`< 2.54`).

    Returns:
        Environment override dictionary placing the wrapper `git` first on PATH.
    """
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    real_git = git_bin()
    wrapper = wrapper_dir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'prev=""\n'
        'for arg in "$@"; do\n'
        '  case "$prev" in\n'
        '    -c|-C) prev=""; continue ;;\n'
        "  esac\n"
        '  case "$arg" in\n'
        '    -c|-C) prev="$arg" ;;\n'
        '    --version|version) echo "git version 2.50.1"; exit 0 ;;\n'
        "    *) break ;;\n"
        "  esac\n"
        "done\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    base_path = _clean_env().get("PATH", "")
    return {"PATH": f"{wrapper_dir}{os.pathsep}{base_path}"}


async def _git_version_tuple(cwd: Path) -> tuple[int, int]:
    """Return the host git `(major, minor)` version tuple.

    Returns:
        Two-integer tuple of host Git major and minor version numbers.
    """
    proc = await run_git(cwd, "--version")
    match = re.search(r"(\d+)\.(\d+)", proc.stdout)
    assert match is not None, proc.stdout
    return (int(match.group(1)), int(match.group(2)))


async def _setup_worktrees_and_install(
    tmp_path: Path,
    *,
    force_pre_254_shim: bool,
) -> tuple[Path, Path, Path, Path, dict[str, str] | None]:
    """Create primary, two initialized worktrees, and an uninitialized worktree, then install.

    Returns:
        Tuple of `(primary, wt1, wt2, wt_uninit, extra_env)`.
    """
    mod = _load_install_hooks_module()
    extra_env = _make_pre_254_git_env(tmp_path / "pre-254-git") if force_pre_254_shim else None
    expected_mode = (
        "shim" if force_pre_254_shim or await _git_version_tuple(tmp_path) < (2, 54) else "config"
    )
    builtin_config = (
        "repos:\n"
        "  - repo: builtin\n"
        "    hooks:\n"
        "      - id: check-yaml\n"
        "      - id: check-merge-conflict\n"
        "        args: [--assume-in-merge]\n"
    )
    primary = await _init_hook_test_repo(tmp_path / "primary", config_yaml=None)
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    wt_uninit = tmp_path / "wt-uninitialized"
    await _run_git_clean(primary, "worktree", "add", "-b", "branch-wt1", str(wt1))
    await _run_git_clean(primary, "worktree", "add", "-b", "branch-wt2", str(wt2))
    await _run_git_clean(primary, "worktree", "add", "-b", "branch-uninit", str(wt_uninit))

    for worktree in (wt1, wt2, wt_uninit):
        (worktree / ".pre-commit-config.yaml").write_text(builtin_config, encoding="utf-8")
        await _run_git_clean(worktree, "add", ".pre-commit-config.yaml")
        await _run_git_clean(worktree, "commit", "--no-verify", "-m", "add prek config")

    for worktree in (wt1, wt2):
        await _provision_worktree_venv(worktree)

    for _ in range(2):
        install_proc = await _run_proc(
            [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--skip-prepare"],
            cwd=wt1,
            extra_env=extra_env,
        )
        assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    git_for_check = str((tmp_path / "pre-254-git" / "git") if force_pre_254_shim else git_bin())
    common_git_dir = primary / ".git"
    installed = mod.inspect_installed_hook(git_for_check, wt1)
    assert installed.mode == expected_mode
    config_text = (common_git_dir / "config").read_text(encoding="utf-8")
    shim_file = common_git_dir / "hooks" / "pre-commit"
    if expected_mode == "config":
        assert installed.location == common_git_dir / "config"
        assert "prek" in config_text
        assert not shim_file.exists()
    else:
        assert installed.location == shim_file
        assert shim_file.is_file()
        assert os.access(shim_file, os.X_OK)
        assert "prek-managed-pre-commit" not in config_text
    assert mod.HOOK_COMMAND in installed.content
    assert "prek" in installed.content
    assert ".venv" not in installed.content
    assert str(wt1) not in installed.content
    assert str(primary) not in installed.content
    return primary, wt1, wt2, wt_uninit, extra_env


async def _exercise_shared_hook_across_worktrees(
    tmp_path: Path,
    *,
    force_pre_254_shim: bool,
) -> None:
    """Exercise two initialized worktrees, post-deletion hooks, and a pre-ticket sibling."""
    primary, wt1, wt2, wt_uninit, extra_env = await _setup_worktrees_and_install(
        tmp_path,
        force_pre_254_shim=force_pre_254_shim,
    )

    # Pre-ticket sibling commits cleanly when both HEAD and index lack .pre-commit-config.yaml.
    (primary / "pre_ticket.txt").write_text("main before ticket 05\n", encoding="utf-8")
    await _run_git_clean(primary, "add", "pre_ticket.txt", extra_env=extra_env)
    pre_proc = await _run_git_clean(primary, "commit", "-m", "pre-ticket", extra_env=extra_env)
    assert pre_proc.returncode == 0

    # Worktree WITH .pre-commit-config.yaml but WITHOUT .venv fails closed instead of skipping.
    (wt_uninit / "note.yaml").write_text("ok: true\n", encoding="utf-8")
    await _run_git_clean(wt_uninit, "add", "note.yaml", extra_env=extra_env)
    uninit_commit = await _run_git_clean(
        wt_uninit,
        "commit",
        "-m",
        "uninit",
        check_ok=False,
        extra_env=extra_env,
    )
    assert uninit_commit.returncode != 0

    # Both initialized worktrees (wt1 and wt2) enforce hooks.
    for worktree, label in ((wt1, "wt1"), (wt2, "wt2")):
        bad_yaml = worktree / f"{label}-bad.yaml"
        bad_yaml.write_text("key: [unclosed\n", encoding="utf-8")
        await _run_git_clean(worktree, "add", bad_yaml.name, extra_env=extra_env)
        bad_proc = await _run_git_clean(
            worktree,
            "commit",
            "-m",
            "block",
            check_ok=False,
            extra_env=extra_env,
        )
        assert bad_proc.returncode != 0

        bad_yaml.write_text("key: valid\n", encoding="utf-8")
        await _run_git_clean(worktree, "add", bad_yaml.name, extra_env=extra_env)
        good_proc = await _run_git_clean(
            worktree,
            "commit",
            "-m",
            f"pass {label}",
            extra_env=extra_env,
        )
        assert good_proc.returncode == 0

    # Remove wt1 (the worktree that installed the hook).
    await _run_git_clean(primary, "worktree", "remove", "--force", str(wt1), extra_env=extra_env)
    assert not wt1.exists()

    # After wt1 deletion: wt2 enforces hooks even with stale env vars, and primary still commits.
    stale_env = dict(extra_env) if extra_env is not None else {}
    stale_env.update(
        {
            "VIRTUAL_ENV": str(wt1 / ".venv"),
            "UV_PROJECT_ENVIRONMENT": str(wt1 / ".venv"),
        },
    )
    bad_after = wt2 / "wt2-after-bad.yaml"
    bad_after.write_text("key: [still-unclosed\n", encoding="utf-8")
    await _run_git_clean(wt2, "add", bad_after.name, extra_env=stale_env)
    blocked_after = await _run_git_clean(
        wt2,
        "commit",
        "-m",
        "block after deletion",
        check_ok=False,
        extra_env=stale_env,
    )
    assert blocked_after.returncode != 0

    bad_after.write_text("key: valid-after\n", encoding="utf-8")
    await _run_git_clean(wt2, "add", bad_after.name, extra_env=stale_env)
    passed_after = await _run_git_clean(wt2, "commit", "-m", "pass after", extra_env=stale_env)
    assert passed_after.returncode == 0

    (primary / "pre_ticket_after.txt").write_text("still commits\n", encoding="utf-8")
    await _run_git_clean(primary, "add", "pre_ticket_after.txt", extra_env=stale_env)
    after_proc = await _run_git_clean(
        primary,
        "commit",
        "-m",
        "pre-ticket after",
        extra_env=stale_env,
    )
    assert after_proc.returncode == 0


@pytest.mark.anyio
async def test_shared_hook_two_worktrees_and_sibling_on_pre_ticket_branch(tmp_path: Path) -> None:
    """Two initialized worktrees enforce hooks across deletion under the host Git mode."""
    await _exercise_shared_hook_across_worktrees(tmp_path, force_pre_254_shim=False)


@pytest.mark.anyio
async def test_shared_hook_two_worktrees_shim_mode_under_pre_254_git(tmp_path: Path) -> None:
    """Git `< 2.54` shim installation enforces identical multi-worktree and sibling semantics."""
    await _exercise_shared_hook_across_worktrees(tmp_path, force_pre_254_shim=True)


@pytest.mark.anyio
@pytest.mark.parametrize("force_pre_254_shim", [False, True])
async def test_shared_hook_fails_on_missing_config_when_in_head_or_index(
    tmp_path: Path,
    *,
    force_pre_254_shim: bool,
) -> None:
    """Unstaged or staged deletion of `.pre-commit-config.yaml` fails closed."""
    extra_env = _make_pre_254_git_env(tmp_path / "pre-254-git") if force_pre_254_shim else None
    builtin_config = "repos:\n  - repo: builtin\n    hooks:\n      - id: check-yaml\n"
    repo = await _init_hook_test_repo(tmp_path / "repo", config_yaml=builtin_config)
    await _provision_worktree_venv(repo)

    install_proc = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--skip-prepare"],
        cwd=repo,
        extra_env=extra_env,
    )
    assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    # Remove .pre-commit-config.yaml from working tree ONLY (unstaged deletion).
    (repo / ".pre-commit-config.yaml").unlink()

    note = repo / "other.yaml"
    note.write_text("ok: true\n", encoding="utf-8")
    await _run_git_clean(repo, "add", note.name, extra_env=extra_env)

    # Committing another staged file with unstaged deletion must fail closed.
    unstaged_proc = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "bypass attempt",
        check_ok=False,
        extra_env=extra_env,
    )
    assert unstaged_proc.returncode != 0
    assert "missing from the working tree" in (unstaged_proc.stdout + unstaged_proc.stderr)

    # Committing with -a while HEAD still has .pre-commit-config.yaml must also fail closed.
    commit_a_proc = await _run_git_clean(
        repo,
        "commit",
        "-a",
        "-m",
        "bypass via -a",
        check_ok=False,
        extra_env=extra_env,
    )
    assert commit_a_proc.returncode != 0
    assert "missing from the working tree" in (commit_a_proc.stdout + commit_a_proc.stderr)

    # Staging deletion (`git rm`) while HEAD still has it must also fail closed.
    await _run_git_clean(repo, "rm", "--quiet", ".pre-commit-config.yaml", extra_env=extra_env)
    staged_del_proc = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "bypass via git rm",
        check_ok=False,
        extra_env=extra_env,
    )
    assert staged_del_proc.returncode != 0
    assert "missing from the working tree" in (staged_del_proc.stdout + staged_del_proc.stderr)

    # Restoring the config re-enables normal hook checks.
    await _run_git_clean(
        repo,
        "reset",
        "HEAD",
        "--",
        ".pre-commit-config.yaml",
        extra_env=extra_env,
    )
    await _run_git_clean(repo, "checkout", "--", ".pre-commit-config.yaml", extra_env=extra_env)
    restored_proc = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "commit with restored config",
        extra_env=extra_env,
    )
    assert restored_proc.returncode == 0


@pytest.mark.anyio
async def test_shim_hook_contains_no_worktree_venv_path_and_passes_without_config(
    tmp_path: Path,
) -> None:
    """Legacy `.git/hooks/pre-commit` shim embeds no `.venv` path and passes without config."""
    repo = await _init_hook_test_repo(tmp_path / "repo", config_yaml=None)
    shim_git_dir = tmp_path / "shim-git-dir"
    shim_git_dir.mkdir()

    proc = await _run_proc(
        [
            sys.executable,
            str(INSTALL_HOOKS_SCRIPT),
            "--skip-prepare",
            "--git-dir",
            str(shim_git_dir),
        ],
        cwd=repo,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    shim = shim_git_dir / "hooks" / "pre-commit"
    assert shim.is_file()
    assert os.access(shim, os.X_OK)
    content = shim.read_text(encoding="utf-8")
    assert "prek" in content
    assert "hook-impl" in content
    assert ".venv" not in content
    assert str(repo) not in content

    pass_through = await _run_proc([str(shim)], cwd=repo)
    assert pass_through.returncode == 0, pass_through.stdout + pass_through.stderr


def _assert_redacted_before_ruff(result: ProcessResult, token: str, token_body: str) -> None:
    """Assert a gate failed on secret scan with redaction and before ruff ran."""
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "REDACTED" in output
    assert token not in output
    assert token_body not in output
    assert "unused-import" not in output
    assert "F401" not in output


@pytest.mark.anyio
async def test_secret_scan_stops_before_ruff_prints_source_excerpts(tmp_path: Path) -> None:
    """A token in a Python file with a ruff lint error never prints in commit or check output."""
    repo = await _init_full_repo_for_gate(tmp_path / "gate-repo")
    install_proc = await _run_proc(
        [sys.executable, str(repo / "scripts" / "install_hooks.py"), "--skip-prepare"],
        cwd=repo,
    )
    assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    fake_token, token_body = _make_fake_github_token(
        ("7Q4m", "K9xW", "2pL6", "nR8v", "T5bY", "3cZ1", "dF0h", "J4sK", "8uM2"),
    )

    leak_py = repo / "src" / "transect_firth" / "leak.py"
    leak_py.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Module with both a lint error and a fake token."""\n\n'
        "import sys\n\n"
        f'API_TOKEN = "{fake_token}"\n',
        encoding="utf-8",
    )

    just_bin = _just_bin()
    path_env = {"PATH": f"{Path(just_bin).parent}{os.pathsep}{_clean_env()['PATH']}"}

    # 1. `just check` with untracked leak.py catches secret first before ruff prints unused-import.
    _assert_redacted_before_ruff(
        await _run_proc([just_bin, "check"], cwd=repo, extra_env=path_env),
        fake_token,
        token_body,
    )

    # 2. `git commit` with staged leak.py catches secret first before ruff prints unused-import.
    await _run_git_clean(repo, "add", "src/transect_firth/leak.py")
    _assert_redacted_before_ruff(
        await _run_git_clean(
            repo,
            "commit",
            "-m",
            "blocked leak",
            check_ok=False,
            extra_env=path_env,
        ),
        fake_token,
        token_body,
    )

    # 3. `just check` with staged leak.py also blocks before ruff runs.
    _assert_redacted_before_ruff(
        await _run_proc([just_bin, "check"], cwd=repo, extra_env=path_env),
        fake_token,
        token_body,
    )


@pytest.mark.anyio
async def test_secret_scan_hardening_dash_nul_staged_and_gitleaks_config(tmp_path: Path) -> None:
    """`secret_scan.py` catches dash-named, NUL-byte, staged-only secrets and resists overrides."""
    repo = await _init_hook_test_repo(
        tmp_path / "hardened-scan-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    (repo / ".gitignore").write_text(".venv/\n.env\n", encoding="utf-8")
    await _run_git_clean(repo, "add", ".gitignore")
    await _run_git_clean(repo, "commit", "-m", "ignore env")

    fake_token, token_body = _make_fake_github_token(
        ("7Q4m", "K9xW", "2pL6", "nR8v", "T5bY", "3cZ1", "dF0h", "J4sK", "8uM2"),
    )
    ignored_token, ignored_body = _make_fake_github_token(
        ("4mP2", "zK9w", "7qL3", "vN8x", "B5tR", "1yH6", "cW0j", "M4sD", "8eF2"),
    )
    (repo / ".env").write_text(f'IGNORED = "{ignored_token}"\n', encoding="utf-8")

    # 1. With only a gitignored `.env` secret, secret_scan.py passes cleanly.
    ok_proc = await _run_proc([sys.executable, str(SECRET_SCAN_SCRIPT)], cwd=repo)
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr

    # 2. Leading-dash filename is caught even with ambient GITLEAKS_CONFIG=/dev/null.
    dash_file = repo / "-dash-leak.txt"
    dash_file.write_text(f'TOKEN = "{fake_token}"\n', encoding="utf-8")
    dash_proc = await _run_proc(
        [sys.executable, str(SECRET_SCAN_SCRIPT)],
        cwd=repo,
        extra_env={"GITLEAKS_CONFIG": os.devnull, "GITLEAKS_CONFIG_TOML": ""},
    )
    dash_out = dash_proc.stdout + dash_proc.stderr
    assert dash_proc.returncode != 0
    assert "REDACTED" in dash_out
    assert fake_token not in dash_out
    assert token_body not in dash_out
    assert ".env" not in dash_out
    assert ignored_body not in dash_out
    dash_file.unlink()

    # 3. File with NUL bytes is NOT skipped by prek `types: [text]` before reaching gitleaks.
    nul_file = repo / "utf16-ish.txt"
    nul_file.write_bytes(f'\x00\x00TOKEN = "{fake_token}"\n'.encode())
    nul_proc = await _run_proc(
        [sys.executable, str(SECRET_SCAN_SCRIPT)],
        cwd=repo,
        extra_env={"GITLEAKS_CONFIG": os.devnull},
    )
    nul_out = nul_proc.stdout + nul_proc.stderr
    assert nul_proc.returncode != 0
    assert "REDACTED" in nul_out
    assert fake_token not in nul_out
    nul_file.unlink()

    # 4. Secret staged in the Git index then overwritten/deleted on disk is STILL caught.
    staged_file = repo / "staged-only.txt"
    staged_file.write_text(f'TOKEN = "{fake_token}"\n', encoding="utf-8")
    await _run_git_clean(repo, "add", staged_file.name)
    staged_file.write_text("clean on disk now\n", encoding="utf-8")
    staged_proc = await _run_proc([sys.executable, str(SECRET_SCAN_SCRIPT)], cwd=repo)
    staged_out = staged_proc.stdout + staged_proc.stderr
    assert staged_proc.returncode != 0
    assert "REDACTED" in staged_out
    assert fake_token not in staged_out
    assert token_body not in staged_out


@pytest.mark.anyio
async def test_gitleaks_blocks_secret_without_printing_value_or_scanning_ignored(
    tmp_path: Path,
) -> None:
    """The gitleaks hook rejects a fake token, redacts it, and ignores gitignored secrets."""
    repo = await _init_hook_test_repo(
        tmp_path / "secret-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    (repo / ".gitignore").write_text(".venv/\n.env\n", encoding="utf-8")
    await _run_git_clean(repo, "add", ".gitignore")
    await _run_git_clean(repo, "commit", "-m", "ignore env")

    staged_token, staged_body = _make_fake_github_token(
        ("9X7k", "Q2mW", "4pL8", "nR5v", "T3bY", "6cZ1", "dF0h", "J8sK", "2uM4"),
    )
    ignored_token, ignored_body = _make_fake_github_token(
        ("4mP2", "zK9w", "7qL3", "vN8x", "B5tR", "1yH6", "cW0j", "M4sD", "8eF2"),
    )

    clean = repo / "clean.txt"
    clean.write_text("nothing secret here\n", encoding="utf-8")
    candidate = repo / "leaked.txt"
    candidate.write_text(f'API_TOKEN = "{staged_token}"\n', encoding="utf-8")
    (repo / ".env").write_text(f'IGNORED_TOKEN = "{ignored_token}"\n', encoding="utf-8")

    # Pass multiple files + ambient GITLEAKS_CONFIG=/dev/null: loop passes one file per call.
    proc = await _run_proc(
        [str(_prek_bin()), "run", "gitleaks", "--files", clean.name, candidate.name],
        cwd=repo,
        extra_env={"UV_OFFLINE": "1", "GITLEAKS_CONFIG": os.devnull},
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, combined
    assert "REDACTED" in combined
    assert staged_token not in combined
    assert staged_body not in combined
    assert ".env" not in combined
    assert ignored_token not in combined
    assert ignored_body not in combined


@pytest.mark.anyio
async def test_detect_private_key_blocks_without_printing_body(tmp_path: Path) -> None:
    """The builtin `detect-private-key` hook rejects PEM keys without printing key contents."""
    repo = await _init_hook_test_repo(
        tmp_path / "key-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    sentinel_body = "synthetic-private-key-body-never-print"
    header = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
    footer = "-----END " + "OPENSSH PRIVATE KEY-----"
    candidate = repo / "key.txt"
    candidate.write_text(f"{header}\n{sentinel_body}\n{footer}\n", encoding="utf-8")

    proc = await _run_proc(
        [str(_prek_bin()), "run", "detect-private-key", "--files", candidate.name],
        cwd=repo,
        extra_env={"UV_OFFLINE": "1"},
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, combined
    assert sentinel_body not in combined


@pytest.mark.anyio
async def test_typos_reports_without_modifying_file(tmp_path: Path) -> None:
    """The `typos` hook reports spelling mistakes in read-only mode without rewriting files."""
    repo = await _init_hook_test_repo(
        tmp_path / "typos-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    misspelling = "sen" + "tance"
    original = f"This {misspelling} has a spelling error.\n"
    candidate = repo / "prose.txt"
    candidate.write_text(original, encoding="utf-8")

    proc = await _run_proc(
        [str(_prek_bin()), "run", "typos", "--files", candidate.name],
        cwd=repo,
        extra_env={"UV_OFFLINE": "1"},
    )
    assert proc.returncode != 0
    assert candidate.read_text(encoding="utf-8") == original


@pytest.mark.anyio
async def test_taplo_check_and_format_isolate_schemas_and_configs(tmp_path: Path) -> None:
    """`check_toml.py` isolates schemas, `TAPLO_CONFIG`, and parent configs offline."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "taplo.toml").write_text(
        (REPO_ROOT / "taplo.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    taplo_env = {"TAPLO_CONFIG": str(tmp_path / "nonexistent-ambient-taplo.toml")}

    # 1. Valid TOML carrying unreachable `#:schema` and `$schema` directives must pass offline.
    directive_toml = work / "with_directive.toml"
    directive_toml.write_text(
        '#:schema https://127.0.0.1:1/unreachable-schema.json\nitems = ["a", "b"]\nkey = 1\n',
        encoding="utf-8",
    )
    (work / "with_schema_field.toml").write_text(
        '"$schema" = "https://127.0.0.1:1/unreachable-schema-field.json"\nkey = 2\n',
        encoding="utf-8",
    )
    ok_proc = await _run_proc(
        [sys.executable, str(CHECK_TOML_SCRIPT), "--cwd", str(work)],
        cwd=REPO_ROOT,
        extra_env=taplo_env,
    )
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr

    # 2. Badly formatted schema-bearing TOML is rejected, then repaired by `--format`.
    directive_toml.write_text(
        '#:schema https://127.0.0.1:1/unreachable-schema.json\nitems = ["a", "b"]\nkey   =   1\n',
        encoding="utf-8",
    )
    fmt_bad = await _run_proc(
        [sys.executable, str(CHECK_TOML_SCRIPT), "--cwd", str(work)],
        cwd=REPO_ROOT,
        extra_env=taplo_env,
    )
    assert fmt_bad.returncode != 0, fmt_bad.stdout + fmt_bad.stderr

    fmt_fix = await _run_proc(
        [sys.executable, str(CHECK_TOML_SCRIPT), "--format", "--cwd", str(work)],
        cwd=REPO_ROOT,
        extra_env=taplo_env,
    )
    assert fmt_fix.returncode == 0, fmt_fix.stdout + fmt_fix.stderr
    assert "key = 1\n" in directive_toml.read_text(encoding="utf-8")

    # 3. Duplicate keys in schema-bearing TOML are still rejected by semantic lint.
    directive_toml.write_text(
        "#:schema https://127.0.0.1:1/unreachable-schema.json\nkey = 1\nkey = 2\n",
        encoding="utf-8",
    )
    dup_bad = await _run_proc(
        [sys.executable, str(CHECK_TOML_SCRIPT), "--cwd", str(work)],
        cwd=REPO_ROOT,
        extra_env=taplo_env,
    )
    assert dup_bad.returncode != 0, dup_bad.stdout + dup_bad.stderr
    assert "conflicting keys" in (dup_bad.stdout + dup_bad.stderr).lower()

    # 4. Syntax errors in schema-bearing TOML are still rejected.
    directive_toml.write_text(
        "#:schema https://127.0.0.1:1/unreachable-schema.json\n[unclosed\n",
        encoding="utf-8",
    )
    syn_bad = await _run_proc(
        [sys.executable, str(CHECK_TOML_SCRIPT), "--cwd", str(work)],
        cwd=REPO_ROOT,
        extra_env=taplo_env,
    )
    assert syn_bad.returncode != 0, syn_bad.stdout + syn_bad.stderr

    # 5. Missing `taplo.toml` uses `--no-auto-config`, ignoring a parent directory's `taplo.toml`.
    parent = tmp_path / "parent-with-bad-taplo"
    child = parent / "child"
    child.mkdir(parents=True)
    (parent / "taplo.toml").write_text('exclude = ["**/*.toml"]\n', encoding="utf-8")
    (child / "bad.toml").write_text("key   =   1\n", encoding="utf-8")
    child_bad = await _run_proc(
        [sys.executable, str(CHECK_TOML_SCRIPT), "--cwd", str(child)],
        cwd=REPO_ROOT,
        extra_env=taplo_env,
    )
    assert child_bad.returncode != 0, child_bad.stdout + child_bad.stderr


@pytest.mark.anyio
async def test_fix_config_repairs_text_hygiene(tmp_path: Path) -> None:
    """Running `.pre-commit-fix.yaml` repairs trailing whitespace, CRLF, and EOF newlines."""
    repo = await _init_hook_test_repo(
        tmp_path / "fix-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    fix_config = repo / ".pre-commit-fix.yaml"
    fix_config.write_text(
        (REPO_ROOT / ".pre-commit-fix.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    candidate = repo / "messy.txt"
    candidate.write_bytes(b"hello   \r\nworld")
    markdown = repo / "note.md"
    markdown.write_bytes(b"# Note\n\nline one  \nline two\n")
    await _run_git_clean(repo, "add", ".pre-commit-fix.yaml", candidate.name, markdown.name)

    first = await _run_proc(
        [str(_prek_bin()), "run", "--all-files", "--config", str(fix_config)],
        cwd=repo,
        extra_env={"UV_OFFLINE": "1"},
    )
    assert first.returncode != 0  # Fixed files in place on pass 1.
    assert candidate.read_bytes() == b"hello\nworld\n"
    assert markdown.read_bytes() == b"# Note\n\nline one  \nline two\n"

    second = await _run_proc(
        [str(_prek_bin()), "run", "--all-files", "--config", str(fix_config)],
        cwd=repo,
        extra_env={"UV_OFFLINE": "1"},
    )
    assert second.returncode == 0, second.stdout + second.stderr


def _assert_redacted_without_marker(
    result: ProcessResult,
    token: str,
    token_body: str,
    marker: Path,
) -> None:
    """Assert secret scan blocked with redaction and nested hook marker was never created."""
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "REDACTED" in output
    assert token not in output
    assert token_body not in output
    assert not marker.exists()


@pytest.mark.anyio
async def test_single_config_mode_blocks_nested_orphan_and_staged_policy_override(
    tmp_path: Path,
) -> None:
    """Explicit `--config` prevents nested orphan projects or staged policies bypassing root."""
    repo = await _init_full_repo_for_gate(tmp_path / "orphan-repo")
    install_proc = await _run_proc(
        [sys.executable, str(repo / "scripts" / "install_hooks.py"), "--skip-prepare"],
        cwd=repo,
    )
    assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    marker = tmp_path / "nested_hook_ran"
    nested_dir = repo / "nested"
    nested_dir.mkdir()
    (nested_dir / ".pre-commit-config.yaml").write_text(
        "orphan: true\n"
        "repos:\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: hijack\n"
        "        name: hijack\n"
        f'        entry: sh -c "touch {marker}"\n'
        "        language: system\n",
        encoding="utf-8",
    )
    fake_token, token_body = _make_fake_github_token(
        ("8W3n", "R5pK", "2vL9", "mT4x", "Q7bY", "1cZ6", "dF0h", "J3sK", "9uM1"),
    )
    leak_file = nested_dir / "leak.txt"
    leak_file.write_text(f'API_TOKEN = "{fake_token}"\n', encoding="utf-8")

    # 1. Worktree secret-scan pass ignores nested orphan config and catches nested/leak.txt.
    _assert_redacted_without_marker(
        await _run_proc([sys.executable, str(repo / "scripts" / "secret_scan.py")], cwd=repo),
        fake_token,
        token_body,
        marker,
    )

    # 2. Installed pre-commit hook ignores nested orphan config and blocks the commit.
    just_bin = _just_bin()
    path_env = {"PATH": f"{Path(just_bin).parent}{os.pathsep}{_clean_env()['PATH']}"}
    await _run_git_clean(repo, "add", "nested/.pre-commit-config.yaml", "nested/leak.txt")
    _assert_redacted_without_marker(
        await _run_git_clean(
            repo,
            "commit",
            "-m",
            "orphan bypass attempt",
            check_ok=False,
            extra_env=path_env,
        ),
        fake_token,
        token_body,
        marker,
    )

    # 3. Staged-blob pass keeps root policy outside materialized inputs even if a tampered
    #    `.pre-commit-config.yaml` is staged alongside a staged-only secret.
    real_config = (repo / ".pre-commit-config.yaml").read_bytes()
    (repo / ".pre-commit-config.yaml").write_text("repos: []\n", encoding="utf-8")
    await _run_git_clean(repo, "add", ".pre-commit-config.yaml")
    (repo / ".pre-commit-config.yaml").write_bytes(real_config)
    leak_file.write_text("clean on disk now\n", encoding="utf-8")
    _assert_redacted_without_marker(
        await _run_proc([sys.executable, str(repo / "scripts" / "secret_scan.py")], cwd=repo),
        fake_token,
        token_body,
        marker,
    )

    # 4. `just lint` ignores nested orphan config and catches the committed nested secret.
    await _run_git_clean(repo, "reset", "HEAD", "--", ".pre-commit-config.yaml")
    leak_file.write_text(f'API_TOKEN = "{fake_token}"\n', encoding="utf-8")
    await _run_git_clean(repo, "add", "nested/.pre-commit-config.yaml", "nested/leak.txt")
    await _run_git_clean(repo, "commit", "--no-verify", "-m", "seed nested orphan")
    _assert_redacted_without_marker(
        await _run_proc([just_bin, "lint"], cwd=repo, extra_env=path_env),
        fake_token,
        token_body,
        marker,
    )


def _seed_untracked_drafts(repo: Path) -> tuple[str, str, str]:
    """Write untracked Python and TOML drafts containing sentinel values.

    Returns:
        Tuple of `(ruff_sentinel, mypy_sentinel, toml_sentinel)`.
    """
    ruff_sentinel = "untracked-ruff-value-never-echo"
    mypy_sentinel = "untracked-mypy-value-never-echo"
    toml_sentinel = "untracked-toml-value-never-echo"
    (repo / "draft_password.py").write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Untracked draft with hardcoded password."""\n\n'
        f'PASSWORD = "{ruff_sentinel}"\n',
        encoding="utf-8",
    )
    (repo / "src" / "transect_firth" / "draft_typed.py").write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Untracked draft with strict-mypy error."""\n\n'
        "def broken(x):\n"
        f'    return "{mypy_sentinel}" + x\n',
        encoding="utf-8",
    )
    (repo / "draft_bad.toml").write_text(
        f'draft_val   =   "{toml_sentinel}"\n',
        encoding="utf-8",
    )
    return (ruff_sentinel, mypy_sentinel, toml_sentinel)


@pytest.mark.anyio
async def test_commit_hooks_never_read_or_print_secrets_from_untracked_drafts(
    tmp_path: Path,
) -> None:
    """Commit-time py-lint, py-typecheck, and toml-check ignore unrelated untracked drafts."""
    repo = await _init_full_repo_for_gate(tmp_path / "draft-repo")
    install_proc = await _run_proc(
        [sys.executable, str(repo / "scripts" / "install_hooks.py"), "--skip-prepare"],
        cwd=repo,
    )
    assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    sentinels = _seed_untracked_drafts(repo)
    just_bin = _just_bin()
    path_env = {"PATH": f"{Path(just_bin).parent}{os.pathsep}{_clean_env()['PATH']}"}

    # 1. Committing a clean staged Python file succeeds without printing any untracked value.
    (repo / "src" / "transect_firth" / "clean_change.py").write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Clean staged module."""\n\n'
        "VALUE: int = 1\n",
        encoding="utf-8",
    )
    await _run_git_clean(repo, "add", "src/transect_firth/clean_change.py")
    ok_commit = await _run_git_clean(repo, "commit", "-m", "clean py", extra_env=path_env)
    for sentinel in sentinels:
        assert sentinel not in (ok_commit.stdout + ok_commit.stderr)

    # 2. Staged lint error fails on staged file without printing untracked drafts.
    bad_py = repo / "src" / "transect_firth" / "staged_lint_err.py"
    bad_py.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Staged lint error."""\n\n'
        "import sys\n",
        encoding="utf-8",
    )
    await _run_git_clean(repo, "add", "src/transect_firth/staged_lint_err.py")
    bad_lint = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "bad lint",
        check_ok=False,
        extra_env=path_env,
    )
    assert bad_lint.returncode != 0
    assert "staged_lint_err.py" in (bad_lint.stdout + bad_lint.stderr)
    for sentinel in sentinels:
        assert sentinel not in (bad_lint.stdout + bad_lint.stderr)
    await _run_git_clean(repo, "reset", "HEAD", "--", "src/transect_firth/staged_lint_err.py")
    bad_py.unlink()

    # 3. Staged mypy strict error fails on staged file without printing untracked drafts.
    bad_type = repo / "src" / "transect_firth" / "staged_type_err.py"
    bad_type.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Staged type error."""\n\n'
        "VALUE: int = 'wrong'\n",
        encoding="utf-8",
    )
    await _run_git_clean(repo, "add", "src/transect_firth/staged_type_err.py")
    bad_type_proc = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "bad type",
        check_ok=False,
        extra_env=path_env,
    )
    assert bad_type_proc.returncode != 0
    assert "staged_type_err.py" in (bad_type_proc.stdout + bad_type_proc.stderr)
    for sentinel in sentinels:
        assert sentinel not in (bad_type_proc.stdout + bad_type_proc.stderr)
    await _run_git_clean(repo, "reset", "HEAD", "--", "src/transect_firth/staged_type_err.py")
    bad_type.unlink()

    # 4. Staged bad TOML fails on staged TOML without reading untracked draft.
    bad_toml = repo / "staged_bad.toml"
    bad_toml.write_text("key   =   1\n", encoding="utf-8")
    await _run_git_clean(repo, "add", "staged_bad.toml")
    bad_toml_proc = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "bad toml",
        check_ok=False,
        extra_env=path_env,
    )
    assert bad_toml_proc.returncode != 0
    assert "staged_bad.toml" in (bad_toml_proc.stdout + bad_toml_proc.stderr)
    for sentinel in sentinels:
        assert sentinel not in (bad_toml_proc.stdout + bad_toml_proc.stderr)
    await _run_git_clean(repo, "reset", "HEAD", "--", "staged_bad.toml")
    bad_toml.unlink()

    # 5. `just check` still performs full-repo checks (reporting draft_password.py).
    full_check = await _run_proc([just_bin, "check"], cwd=repo, extra_env=path_env)
    assert full_check.returncode != 0
    assert "draft_password.py" in (full_check.stdout + full_check.stderr)


@pytest.mark.anyio
async def test_config_change_and_direct_prek_run_ignore_untracked_drafts(tmp_path: Path) -> None:
    """Staging linter configs or running `prek` directly ignores untracked drafts and pre-scans."""
    repo = await _init_full_repo_for_gate(tmp_path / "cfg-scope-repo")
    install_proc = await _run_proc(
        [sys.executable, str(repo / "scripts" / "install_hooks.py"), "--skip-prepare"],
        cwd=repo,
    )
    assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    sentinels = _seed_untracked_drafts(repo)
    just_bin = _just_bin()
    path_env = {
        "PATH": f"{Path(just_bin).parent}{os.pathsep}{_clean_env()['PATH']}",
        "UV_OFFLINE": "1",
    }

    # 1. Direct `prek run --config ... --all-files` (without TRANSECT_FIRTH_HOOK_SCOPE) never
    #    reads untracked drafts.
    direct_prek = await _run_proc(
        [str(_prek_bin()), "run", "--config", ".pre-commit-config.yaml", "--all-files"],
        cwd=repo,
        extra_env=path_env,
    )
    assert direct_prek.returncode == 0, direct_prek.stdout + direct_prek.stderr
    for sentinel in sentinels:
        assert sentinel not in (direct_prek.stdout + direct_prek.stderr)

    # 2. Committing a `ruff.toml` change checks tracked Python files without reading drafts.
    ruff_cfg = repo / "ruff.toml"
    ruff_cfg.write_text(f"{ruff_cfg.read_text(encoding='utf-8')}# scope check\n", encoding="utf-8")
    await _run_git_clean(repo, "add", "ruff.toml")
    cfg_ok = await _run_git_clean(repo, "commit", "-m", "touch ruff config", extra_env=path_env)
    for sentinel in sentinels:
        assert sentinel not in (cfg_ok.stdout + cfg_ok.stderr)

    # 3. Staging `ruff.toml` when a tracked file holds a secret (plus a ruff issue) triggers
    #    the redacted secret pre-scan before ruff can print any source line.
    fake_token, token_body = _make_fake_github_token(
        ("4N7k", "P2wQ", "9vL1", "xT6m", "H3bY", "8cZ5", "dF0h", "J4sK", "2uM9"),
    )
    tracked_leak = repo / "src" / "transect_firth" / "tracked_leak.py"
    tracked_leak.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Tracked leak."""\n\n'
        f'PASSWORD = "{fake_token}"\n',
        encoding="utf-8",
    )
    await _run_git_clean(repo, "add", "src/transect_firth/tracked_leak.py")
    await _run_git_clean(repo, "commit", "--no-verify", "-m", "seed tracked leak")

    ruff_cfg.write_text(
        f"{ruff_cfg.read_text(encoding='utf-8')}# scope check 2\n",
        encoding="utf-8",
    )
    await _run_git_clean(repo, "add", "ruff.toml")
    cfg_blocked = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "touch ruff config with tracked leak",
        check_ok=False,
        extra_env=path_env,
    )
    blocked_out = cfg_blocked.stdout + cfg_blocked.stderr
    assert cfg_blocked.returncode != 0
    assert "REDACTED" in blocked_out
    assert fake_token not in blocked_out
    assert token_body not in blocked_out
    for sentinel in sentinels:
        assert sentinel not in blocked_out


@pytest.mark.anyio
async def test_gitleaks_ignores_checkout_gitleaksignore_and_inline_allow(tmp_path: Path) -> None:
    """Checkout `.gitleaksignore` and inline `# gitleaks:allow` cannot suppress a credential."""
    repo = await _init_hook_test_repo(
        tmp_path / "ignore-bypass-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    fake_token, token_body = _make_fake_github_token(
        ("5R2m", "K8wQ", "3pL7", "nV4x", "T6bY", "9cZ1", "dF0h", "J2sK", "7uM3"),
    )
    (repo / ".gitleaksignore").write_text("allowed.txt:github-pat:1\n", encoding="utf-8")
    (repo / "allowed.txt").write_text(
        f'API_TOKEN = "{fake_token}"  # gitleaks:allow\n',
        encoding="utf-8",
    )

    hook_proc = await _run_proc(
        [
            str(_prek_bin()),
            "run",
            "--config",
            str(repo / ".pre-commit-config.yaml"),
            "gitleaks",
            "--files",
            "allowed.txt",
        ],
        cwd=repo,
        extra_env={"UV_OFFLINE": "1"},
    )
    hook_out = hook_proc.stdout + hook_proc.stderr
    assert hook_proc.returncode != 0
    assert "REDACTED" in hook_out
    assert fake_token not in hook_out
    assert token_body not in hook_out

    scan_proc = await _run_proc([sys.executable, str(SECRET_SCAN_SCRIPT)], cwd=repo)
    scan_out = scan_proc.stdout + scan_proc.stderr
    assert scan_proc.returncode != 0
    assert "REDACTED" in scan_out
    assert fake_token not in scan_out
    assert token_body not in scan_out


@pytest.mark.anyio
@pytest.mark.parametrize("index_flag", ["--assume-unchanged", "--skip-worktree"])
async def test_secret_scan_catches_assume_unchanged_and_skip_worktree_index_secrets(
    tmp_path: Path,
    index_flag: str,
) -> None:
    """Index blobs under `--assume-unchanged` or `--skip-worktree` are still scanned."""
    repo = await _init_hook_test_repo(
        tmp_path / f"index-flag-{index_flag.lstrip('-')}",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    fake_token, token_body = _make_fake_github_token(
        ("6T9n", "M3xW", "8pL1", "qR4v", "B2bY", "5cZ7", "dF0h", "J1sK", "4uM8"),
    )
    target = repo / "hidden_in_index.txt"
    target.write_text(f'API_TOKEN = "{fake_token}"\n', encoding="utf-8")
    await _run_git_clean(repo, "add", target.name)
    await _run_git_clean(repo, "commit", "--no-verify", "-m", "seed index blob")

    await _run_git_clean(repo, "update-index", index_flag, target.name)
    target.write_text("clean working tree content\n", encoding="utf-8")

    # Plain `git diff` reports nothing because the index flag hides the worktree change.
    diff_proc = await _run_git_clean(repo, "diff", "--name-only")
    assert not diff_proc.stdout.strip()

    # `scripts/secret_scan.py` enumerates index blobs directly and still catches the secret.
    scan_proc = await _run_proc([sys.executable, str(SECRET_SCAN_SCRIPT)], cwd=repo)
    scan_out = scan_proc.stdout + scan_proc.stderr
    assert scan_proc.returncode != 0
    assert "REDACTED" in scan_out
    assert fake_token not in scan_out
    assert token_body not in scan_out

    # Deleting the file on disk under the index flag must still scan and catch the index blob.
    target.unlink()
    del_proc = await _run_proc([sys.executable, str(SECRET_SCAN_SCRIPT)], cwd=repo)
    del_out = del_proc.stdout + del_proc.stderr
    assert del_proc.returncode != 0
    assert "REDACTED" in del_out
    assert fake_token not in del_out
    assert token_body not in del_out


@pytest.mark.anyio
@pytest.mark.parametrize("index_flag", ["--assume-unchanged", "--skip-worktree"])
async def test_commit_hook_blocks_assume_unchanged_and_skip_worktree_index_secrets(
    tmp_path: Path,
    index_flag: str,
) -> None:
    """Real commits with `--assume-unchanged` or `--skip-worktree` secrets are blocked redacted."""
    repo = await _init_full_repo_for_gate(tmp_path / f"commit-{index_flag.lstrip('-')}")
    install_proc = await _run_proc(
        [sys.executable, str(repo / "scripts" / "install_hooks.py"), "--skip-prepare"],
        cwd=repo,
    )
    assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    path_env = {"PATH": f"{Path(_just_bin()).parent}{os.pathsep}{_clean_env()['PATH']}"}
    head_before = (await _run_git_clean(repo, "rev-parse", "HEAD")).stdout.strip()

    # 1. Stage a Python file with a fake token, hide worktree edits via the index flag, and
    #    overwrite the working tree with a lint-failing clean file: commit must block in
    #    redacted `staged-secret-scan` before `py-lint` ever runs.
    fake_token, token_body = _make_fake_github_token(
        ("2V7m", "L9pQ", "4xR1", "kT6n", "C8bY", "3wZ5", "dF0h", "J6sK", "1uM4"),
    )
    hidden_py = repo / "src" / "transect_firth" / "hidden_flag.py"
    hidden_py.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Hidden index token."""\n\n'
        f'API_TOKEN = "{fake_token}"\n',
        encoding="utf-8",
    )
    await _run_git_clean(repo, "add", "src/transect_firth/hidden_flag.py")
    await _run_git_clean(repo, "update-index", index_flag, "src/transect_firth/hidden_flag.py")
    hidden_py.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Clean on disk with a lint violation."""\n\n'
        "import sys\n",
        encoding="utf-8",
    )
    commit_proc = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "attempt commit with flagged index secret",
        check_ok=False,
        extra_env=path_env,
    )
    commit_out = commit_proc.stdout + commit_proc.stderr
    assert commit_proc.returncode != 0
    assert (await _run_git_clean(repo, "rev-parse", "HEAD")).stdout.strip() == head_before
    assert "REDACTED" in commit_out
    assert fake_token not in commit_out
    assert token_body not in commit_out
    assert "unused-import" not in commit_out

    # 2. Staged private key deleted on disk under the index flag is also blocked before commit.
    await _run_git_clean(
        repo,
        "rm",
        "--sparse",
        "-f",
        "--cached",
        "src/transect_firth/hidden_flag.py",
    )
    hidden_py.unlink()
    key_file = repo / "hidden_key.txt"
    key_header = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
    key_footer = "-----END " + "OPENSSH PRIVATE KEY-----"
    key_file.write_text(f"{key_header}\nfake-key-material\n{key_footer}\n", encoding="utf-8")
    await _run_git_clean(repo, "add", key_file.name)
    await _run_git_clean(repo, "update-index", index_flag, key_file.name)
    key_file.unlink()
    key_commit = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "attempt commit with deleted flagged private key",
        check_ok=False,
        extra_env=path_env,
    )
    assert key_commit.returncode != 0
    assert (await _run_git_clean(repo, "rev-parse", "HEAD")).stdout.strip() == head_before
    assert "fake-key-material" not in (key_commit.stdout + key_commit.stderr)


@pytest.mark.anyio
async def test_staged_index_secret_scan_respects_git_index_file(tmp_path: Path) -> None:
    """`scripts/secret_scan.py --staged-index` reads blobs from active `GIT_INDEX_FILE`."""
    repo = await _init_hook_test_repo(
        tmp_path / "alt-index-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    fake_token, token_body = _make_fake_github_token(
        ("9K4p", "W7mQ", "1vL8", "rT3x", "N5bY", "6cZ2", "dF0h", "J8sK", "3uM7"),
    )
    alt_index = tmp_path / "custom.index"
    shutil.copyfile(repo / ".git" / "index", alt_index)

    target = repo / "only_in_alt_index.txt"
    target.write_text(f'API_TOKEN = "{fake_token}"\n', encoding="utf-8")
    await _run_git_clean(
        repo,
        "add",
        target.name,
        extra_env={"GIT_INDEX_FILE": str(alt_index)},
    )
    target.write_text("clean on disk\n", encoding="utf-8")

    # Default index does not contain `only_in_alt_index.txt`; `GIT_INDEX_FILE` does.
    default_proc = await _run_proc(
        [sys.executable, str(SECRET_SCAN_SCRIPT), "--staged-index"],
        cwd=repo,
    )
    assert default_proc.returncode == 0, default_proc.stdout + default_proc.stderr

    alt_proc = await _run_proc(
        [sys.executable, str(SECRET_SCAN_SCRIPT), "--staged-index"],
        cwd=repo,
        extra_env={
            "GIT_INDEX_FILE": str(alt_index),
            "TRANSECT_FIRTH_HOOK_SCOPE": "staged",
        },
    )
    alt_out = alt_proc.stdout + alt_proc.stderr
    assert alt_proc.returncode != 0
    assert "REDACTED" in alt_out
    assert fake_token not in alt_out
    assert token_body not in alt_out


@pytest.mark.anyio
async def test_commit_mypy_prescans_imported_untracked_draft_before_type_comment_echo(
    tmp_path: Path,
) -> None:
    """Commit-time `py-typecheck` pre-scans importable untracked drafts before mypy runs."""
    repo = await _init_full_repo_for_gate(tmp_path / "mypy-import-repo")
    install_proc = await _run_proc(
        [sys.executable, str(repo / "scripts" / "install_hooks.py"), "--skip-prepare"],
        cwd=repo,
    )
    assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    fake_token, token_body = _make_fake_github_token(
        ("3M8k", "Q4vW", "7pL2", "tR9x", "D1bY", "5cZ6", "dF0h", "J7sK", "8uM2"),
    )
    (repo / "src" / "transect_firth" / "untracked_draft_mod.py").write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Untracked draft imported by a staged file."""\n\n'
        f"VALUE = 1  # type: {fake_token}\n",
        encoding="utf-8",
    )
    (repo / "src" / "transect_firth" / "caller_mod.py").write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Staged module importing an untracked draft."""\n\n'
        "from transect_firth.untracked_draft_mod import VALUE\n\n"
        "TOTAL: int = VALUE\n",
        encoding="utf-8",
    )
    await _run_git_clean(repo, "add", "src/transect_firth/caller_mod.py")
    head_before = (await _run_git_clean(repo, "rev-parse", "HEAD")).stdout.strip()
    path_env = {"PATH": f"{Path(_just_bin()).parent}{os.pathsep}{_clean_env()['PATH']}"}

    commit_proc = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "import untracked draft with secret type comment",
        check_ok=False,
        extra_env=path_env,
    )
    commit_out = commit_proc.stdout + commit_proc.stderr
    assert commit_proc.returncode != 0
    assert (await _run_git_clean(repo, "rev-parse", "HEAD")).stdout.strip() == head_before
    assert "REDACTED" in commit_out
    assert fake_token not in commit_out
    assert token_body not in commit_out
    assert "syntax error in type comment" not in commit_out


@pytest.mark.anyio
async def test_toml_check_rejects_glob_metacharacter_staged_paths(tmp_path: Path) -> None:
    """Scoped `check_toml.py` rejects TOML paths with glob metacharacters instead of expanding."""
    repo = await _init_full_repo_for_gate(tmp_path / "toml-glob-repo")
    install_proc = await _run_proc(
        [sys.executable, str(repo / "scripts" / "install_hooks.py"), "--skip-prepare"],
        cwd=repo,
    )
    assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    # Clean `a1.toml` would match unescaped glob `a[1].toml`, hiding bad `a[1].toml`.
    (repo / "a1.toml").write_text("good = 1\n", encoding="utf-8")
    (repo / "a[1].toml").write_text("bad   =   1\n", encoding="utf-8")
    (repo / "a_untracked.toml").write_text("untracked   =   1\n", encoding="utf-8")
    await _run_git_clean(repo, "add", "a[1].toml")

    head_before = (await _run_git_clean(repo, "rev-parse", "HEAD")).stdout.strip()
    path_env = {"PATH": f"{Path(_just_bin()).parent}{os.pathsep}{_clean_env()['PATH']}"}
    commit_proc = await _run_git_clean(
        repo,
        "commit",
        "-m",
        "attempt bracket toml filename",
        check_ok=False,
        extra_env=path_env,
    )
    commit_out = commit_proc.stdout + commit_proc.stderr
    assert commit_proc.returncode != 0
    assert (await _run_git_clean(repo, "rev-parse", "HEAD")).stdout.strip() == head_before
    assert "glob metacharacter" in commit_out

    # Wildcard filename `a*b.toml` is also rejected before taplo can expand to other files.
    await _run_git_clean(repo, "reset", "HEAD", "--", "a[1].toml")
    (repo / "a[1].toml").unlink()
    (repo / "a*b.toml").write_text("good = 1\n", encoding="utf-8")
    await _run_git_clean(repo, "add", "a*b.toml")
    star_proc = await _run_proc(
        [sys.executable, str(repo / "scripts" / "check_toml.py")],
        cwd=repo,
        extra_env={"TRANSECT_FIRTH_HOOK_SCOPE": "staged"},
    )
    star_out = star_proc.stdout + star_proc.stderr
    assert star_proc.returncode != 0
    assert "glob metacharacter" in star_out
    assert "a_untracked.toml" not in star_out


def test_parse_hadolint_pin_and_warm_verify_digests(tmp_path: Path) -> None:
    """`parse_hadolint_pin` and `warm_hadolint` enforce SHA-pinned revs and exact binary hashes."""
    mod = _load_install_hooks_module()
    rev, version = mod.parse_hadolint_pin(REPO_ROOT / ".pre-commit-config.yaml")
    assert COMMIT_SHA_RE.match(rev)
    assert re.match(r"^[0-9]+\.[0-9]+\.[0-9]+$", version)

    bad_cfg = tmp_path / ".pre-commit-config.yaml"
    bad_cfg.write_text(
        "repos:\n  - repo: https://github.com/hadolint/hadolint\n    rev: v2.16.1\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="expected 40-hex rev"):
        mod.parse_hadolint_pin(bad_cfg)

    binary_bytes = b"#!/bin/sh\necho hadolint-test\n"
    good_asset = mod.HadolintReleaseAsset(
        asset_name="hadolint-test",
        binary_sha256=hashlib.sha256(binary_bytes).hexdigest(),
    )
    cache_dir = tmp_path / "cache"
    dest = cache_dir / "tools" / "hadolint" / version / "hadolint"
    url = f"https://github.com/hadolint/hadolint/releases/download/v{version}/hadolint-test"
    opener = _FakeHttpsOpener(binary_bytes)

    with pytest.raises(RuntimeError, match="hadolint binary SHA-256 mismatch"):
        mod.provision_hadolint_from_url(
            url,
            dest,
            mod.HadolintReleaseAsset(asset_name="hadolint-test", binary_sha256="f" * 64),
            opener=opener,
        )
    assert not dest.exists()

    installed = mod.warm_hadolint(
        REPO_ROOT,
        cache_dir,
        download_url=url,
        asset=good_asset,
        opener=opener,
    )
    assert installed == dest
    assert dest.read_bytes() == binary_bytes
    assert os.access(dest, os.X_OK)
    assert (
        mod.verify_hadolint_binary(cache_dir, version, expected_sha256=good_asset.binary_sha256)
        == dest
    )
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        mod.verify_hadolint_binary(cache_dir, version, expected_sha256="0" * 64)


@pytest.mark.anyio
async def test_hadolint_check_fails_closed_strips_env_and_catches_violation(
    tmp_path: Path,
) -> None:
    """`check_hadolint.py` fails closed on bad cache, ignores `HADOLINT_*`, and catches errors."""
    empty_cache = tmp_path / "empty-prek-cache"
    empty_cache.mkdir()

    missing = await _run_proc(
        [sys.executable, str(CHECK_HADOLINT_SCRIPT), str(REPO_ROOT / "Dockerfile")],
        cwd=REPO_ROOT,
        extra_env={"PREK_HOME": str(empty_cache)},
    )
    assert missing.returncode == 1
    assert "missing verified hadolint" in (missing.stdout + missing.stderr).lower()

    # Even with zero files, a missing verified hadolint binary must still fail closed.
    missing_empty_files = await _run_proc(
        [sys.executable, str(CHECK_HADOLINT_SCRIPT)],
        cwd=REPO_ROOT,
        extra_env={"PREK_HOME": str(empty_cache)},
    )
    assert missing_empty_files.returncode == 1
    assert (
        "missing verified hadolint"
        in (missing_empty_files.stdout + missing_empty_files.stderr).lower()
    )

    mod = _load_install_hooks_module()
    _, version = mod.parse_hadolint_pin(REPO_ROOT / ".pre-commit-config.yaml")
    bogus_dir = empty_cache / "tools" / "hadolint" / version
    bogus_dir.mkdir(parents=True)
    bogus = bogus_dir / "hadolint"
    bogus.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bogus.chmod(0o755)

    tampered = await _run_proc(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--verify-hadolint"],
        cwd=REPO_ROOT,
        extra_env={"PREK_HOME": str(empty_cache)},
    )
    assert tampered.returncode == 1
    assert "sha-256 mismatch" in (tampered.stdout + tampered.stderr).lower()

    # Deliberate violation must fail even when HADOLINT_NOFAIL=1 and HADOLINT_IGNORE=DL3007.
    bad_dockerfile = tmp_path / "Dockerfile"
    bad_dockerfile.write_text("FROM ubuntu:latest\n", encoding="utf-8")
    viol = await _run_proc(
        [sys.executable, str(CHECK_HADOLINT_SCRIPT), "--cwd", str(tmp_path), str(bad_dockerfile)],
        cwd=REPO_ROOT,
        extra_env={
            "HADOLINT_NOFAIL": "1",
            "HADOLINT_IGNORE": "DL3007",
            "HADOLINT_FAILURE_THRESHOLD": "none",
        },
    )
    assert viol.returncode != 0
    assert "DL3007" in (viol.stdout + viol.stderr)

    # The real repository Dockerfile passes cleanly offline without Docker.
    clean = await _run_proc(
        [sys.executable, str(CHECK_HADOLINT_SCRIPT), str(REPO_ROOT / "Dockerfile")],
        cwd=REPO_ROOT,
    )
    assert clean.returncode == 0, clean.stdout + clean.stderr


@pytest.mark.anyio
async def test_prek_hadolint_hook_runs_offline_and_ignores_untracked_config(
    tmp_path: Path,
) -> None:
    """`prek run hadolint` lints Dockerfiles offline and ignores untracked `.hadolint.yaml`."""
    repo = await _init_full_repo_for_gate(tmp_path / "hadolint-prek-repo")
    prek_cmd = [str(_prek_bin()), "run", "--config", ".pre-commit-config.yaml", "hadolint"]

    # Clean repository Dockerfile passes via prek offline.
    ok = await _run_proc([*prek_cmd, "--files", "Dockerfile"], cwd=repo)
    assert ok.returncode == 0, ok.stdout + ok.stderr

    # An untracked .hadolint.yaml attempting to silence DL3007 must be ignored.
    (repo / ".hadolint.yaml").write_text("ignored:\n  - DL3007\n", encoding="utf-8")
    (repo / "Dockerfile-bad").write_text("FROM ubuntu:latest\n", encoding="utf-8")
    (repo / "Containerfile").write_text("FROM alpine:latest\n", encoding="utf-8")

    bad_df = await _run_proc([*prek_cmd, "--files", "Dockerfile-bad"], cwd=repo)
    assert bad_df.returncode != 0
    assert "DL3007" in (bad_df.stdout + bad_df.stderr)

    bad_cf = await _run_proc([*prek_cmd, "--files", "Containerfile"], cwd=repo)
    assert bad_cf.returncode != 0
    assert "DL3007" in (bad_cf.stdout + bad_cf.stderr)
