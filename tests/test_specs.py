# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the Allium specifications, shared policy, `just spec-gate`, and prek hook."""

import importlib.metadata
import importlib.util
import os
import re
import shutil
import sys
import tomllib
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

import alliumpy
import anyio
import pytest

from git_helpers import ProcessResult, isolated_git_env, run_git

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
SPEC_GATE_SCRIPT = REPO_ROOT / "scripts" / "spec_gate.py"
SPEC_GATE_CONFIG = REPO_ROOT / "docs" / "specs" / "spec-gate.toml"
SPECS_DIR = REPO_ROOT / "docs" / "specs"
ROOT_SPEC = SPECS_DIR / "transect-firth.allium"

EXIT_PASSED = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_NO_REPORT = 3

_CLEAN_SPEC = """-- allium: 3
entity Item {}

rule EmitItem {
    when: item: Item.created
    ensures: Item.created()
}
"""

_INFO_ONLY_SPEC = """-- allium: 3
entity Item {
    label: String
    note: String
}

entity Actor {}

surface Entry {
    facing actor: Actor

    provides:
        ItemAdded(actor, label)
}

rule AddItem {
    when: ItemAdded(actor, label)
    ensures: Item.created(label: label)
}
"""

_WARNING_SPEC = """-- allium: 3
value UnusedValue {
    label: String
}
"""

_EMPTY_EXTERNAL_ENTITY_SPEC = """-- allium: 3
external entity Placeholder {}
"""

_ERROR_SPEC = """-- allium: 3
entity Broken {
"""

_FINDING_ONLY_SPEC = """-- allium: 3
entity Request {
    approved: Boolean
    status: draft | finalized

    transitions status {
        draft -> finalized
        terminal: finalized
    }
}

entity Operator {}

surface Console {
    facing operator: Operator

    provides:
        RequestCreated(operator)
        FinalizeRequested(operator, request)
}

rule CreateRequest {
    when: RequestCreated(operator)
    ensures: Request.created(status: draft)
}

rule FinalizeRequest {
    when: FinalizeRequested(operator, request)
    requires: request.status = draft
    requires: request.approved = true
    ensures: request.status = finalized
}
"""

# Known upstream allium-parser 3.6.1 panic trigger: identifier, '/', then a multi-byte character
# (Cyrillic small letter ha, U+0445) at top-level declaration position.
_CRASHING_SPEC = "z/\u0445\n"


def _load_spec_gate_module() -> ModuleType:
    """Load `scripts/spec_gate.py` as a module without mutating `sys.path`.

    Returns:
        Imported `spec_gate` module object.
    """
    assert SPEC_GATE_SCRIPT.is_file(), f"missing spec gate script: {SPEC_GATE_SCRIPT}"
    spec = importlib.util.spec_from_file_location("spec_gate", SPEC_GATE_SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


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


def _uv_bin() -> str:
    """Resolve `uv` on PATH.

    Returns:
        Absolute path to `uv`.
    """
    resolved = shutil.which("uv")
    assert resolved is not None, "uv executable not found on PATH"
    return resolved


def _spec_gate_env(*, github_actions: str | None) -> dict[str, str]:
    """Build an offline child-process environment for invoking `just spec-gate`.

    Returns:
        Sanitized environment dictionary with explicit `GITHUB_ACTIONS` state.
    """
    env = isolated_git_env(strip_virtual_env=True)
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    env.pop("TRANSECT_FIRTH_HOOK_SCOPE", None)
    env.pop("PRE_COMMIT", None)
    env["UV_OFFLINE"] = "1"
    if github_actions is None:
        env.pop("GITHUB_ACTIONS", None)
    else:
        env["GITHUB_ACTIONS"] = github_actions
    return env


async def _run_just_spec_gate(
    *paths: str | Path,
    cwd: Path = REPO_ROOT,
    github_actions: str | None = None,
) -> ProcessResult:
    """Run `just spec-gate` offline through anyio and capture its exit status and streams.

    Returns:
        Decoded process returncode, stdout, and stderr.
    """
    cmd = [_just_bin(), "spec-gate", *(str(path) for path in paths)]
    proc = await anyio.run_process(
        cmd,
        cwd=cwd,
        env=_spec_gate_env(github_actions=github_actions),
        check=False,
    )
    return ProcessResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


def _discover_allium_files(paths: Sequence[Path]) -> set[Path]:
    """Walk `paths` explicitly so unsearchable directories fail instead of disappearing.

    Returns:
        Set of resolved `.allium` file paths discovered under `paths`.

    Raises:
        AssertionError: If any requested path does not exist.
    """
    discovered: set[Path] = set()
    pending: deque[Path] = deque(paths)
    seen_dirs: set[Path] = set()
    while pending:
        current = pending.popleft()
        if not current.exists():
            msg = f"spec path does not exist: {current}"
            raise AssertionError(msg)
        if current.is_dir():
            resolved_dir = current.resolve()
            if resolved_dir in seen_dirs:
                continue
            seen_dirs.add(resolved_dir)
            with os.scandir(current) as entries:
                for entry in entries:
                    entry_path = Path(entry.path)
                    if entry.is_dir():
                        pending.append(entry_path)
                    elif entry_path.suffix == ".allium":
                        discovered.add(entry_path.resolve())
        elif current.suffix == ".allium":
            discovered.add(current.resolve())
    return discovered


def _assert_policy_passes(
    check_report: alliumpy.Report,
    analyse_report: alliumpy.Report,
    *,
    fail_on: str,
    fail_on_findings: bool,
) -> None:
    """Assert report diagnostics and findings satisfy the shared gate policy."""
    mod = _load_spec_gate_module()
    failing: frozenset[str] = mod.failing_severities(fail_on)

    for label, report in (("check", check_report), ("analyse", analyse_report)):
        for file_report in report.files:
            assert isinstance(file_report, alliumpy.FileReport)
            bad_diags = [
                diag
                for diag in file_report.diagnostics
                if isinstance(diag, alliumpy.Diagnostic) and diag.severity in failing
            ]
            assert not bad_diags, (
                f"alliumpy.{label} reported diagnostics at or above {fail_on!r} "
                f"in {file_report.spec_file}: {bad_diags}"
            )

    if fail_on_findings:
        for file_report in analyse_report.files:
            findings = [
                finding
                for finding in file_report.findings
                if isinstance(finding, alliumpy.Finding)
            ]
            assert not findings, (
                f"alliumpy.analyse reported findings in {file_report.spec_file}: {findings}"
            )


def _assert_specs_pass_in_process(
    spec_paths: Sequence[Path],
    *,
    fail_on: str,
    fail_on_findings: bool,
) -> tuple[alliumpy.Report, alliumpy.Report]:
    """Run `alliumpy.check` and `alliumpy.analyse` in process and enforce the full gate contract.

    Checks report status and stderr before inspecting `FileReport` entries, because
    `alliumpy` reports empty inputs and unreadable files through `status` and `stderr`
    rather than as `FileReport` values.

    Returns:
        Tuple of `(check_report, analyse_report)` when every invariant holds.
    """
    raw_paths = [str(path) for path in spec_paths]
    check_report = alliumpy.check(raw_paths)
    analyse_report = alliumpy.analyse(raw_paths)
    assert isinstance(check_report, alliumpy.Report)
    assert isinstance(analyse_report, alliumpy.Report)

    # Check status and stderr first so empty inputs and unreadable files fail immediately.
    for label, report in (("check", check_report), ("analyse", analyse_report)):
        assert report.status == EXIT_PASSED, (
            f"alliumpy.{label} exited {report.status} (stderr={report.stderr!r})"
        )
        assert not report.stderr, f"alliumpy.{label} wrote to stderr: {report.stderr!r}"

    expected_files = _discover_allium_files(spec_paths)
    assert expected_files, f"no .allium files found under {raw_paths!r}"

    for label, report in (("check", check_report), ("analyse", analyse_report)):
        reported_list = [Path(file_report.spec_file).resolve() for file_report in report.files]
        reported_set = set(reported_list)
        assert len(reported_list) == len(reported_set), (
            f"alliumpy.{label} returned duplicate FileReport entries: {reported_list}"
        )
        assert reported_set == expected_files, (
            f"alliumpy.{label} file set mismatch: expected {sorted(expected_files)}, "
            f"got {sorted(reported_set)}"
        )

    _assert_policy_passes(
        check_report,
        analyse_report,
        fail_on=fail_on,
        fail_on_findings=fail_on_findings,
    )
    return (check_report, analyse_report)


def _verify_alliumpy_versions(config_path: Path) -> None:
    """Assert installed `alliumpy` distribution and `ALLIUM_VERSION` match `config_path`."""
    mod = _load_spec_gate_module()
    cfg = mod.load_config(config_path)
    assert cfg.allium_version == alliumpy.ALLIUM_VERSION, (
        f"alliumpy.ALLIUM_VERSION is {alliumpy.ALLIUM_VERSION!r}, "
        f"expected {cfg.allium_version!r} from {config_path}"
    )
    installed_version = importlib.metadata.version("alliumpy")
    assert installed_version == cfg.distribution_version, (
        f"installed alliumpy version is {installed_version!r}, "
        f"expected {cfg.distribution_version!r} from {config_path}"
    )


def _write_text(path: Path, text: str) -> Path:
    """Create parent directories and write UTF-8 text synchronously.

    Returns:
        Written file path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_dir(path: Path) -> Path:
    """Create a directory synchronously.

    Returns:
        Created directory path.
    """
    path.mkdir(parents=True, exist_ok=True)
    return path


def _chmod_path(path: Path, mode: int) -> None:
    """Change permissions on `path` synchronously."""
    path.chmod(mode)


def _make_fake_github_token(parts: tuple[str, ...]) -> tuple[str, str]:
    """Assemble a synthetic GitHub PAT at runtime so test source never embeds a literal token.

    Returns:
        Tuple of `(full_token, body)`.
    """
    body = "".join(parts)
    return ("gh" + "p_" + body, body)


def _prepare_hook_test_repo(repo: Path) -> Path:
    """Populate a temporary git repo containing the real gate files and `docs/specs/`.

    Returns:
        Path to the temporary repository root.
    """
    repo.mkdir(parents=True, exist_ok=True)
    for rel in (
        ".editorconfig",
        ".gitignore",
        ".markdownlint-cli2.jsonc",
        ".pre-commit-config.yaml",
        ".pre-commit-fix.yaml",
        ".python-version",
        "Justfile",
        "LICENSE",
        "_typos.toml",
        "lychee.toml",
        "mypy.ini",
        "pyproject.toml",
        "pytest.ini",
        "ruff.toml",
        "taplo.toml",
        "uv.lock",
    ):
        (repo / rel).write_bytes((REPO_ROOT / rel).read_bytes())
    (repo / "README.md").write_text("# transect-firth\n", encoding="utf-8")
    for folder in ("src", "scripts"):
        shutil.copytree(REPO_ROOT / folder, repo / folder)
    shutil.copytree(SPECS_DIR, repo / "docs" / "specs")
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
    return repo


# ------------------------------------------------ in-process API & controls ---


def test_repo_specs_pass_in_process_check_analyse_and_parse() -> None:
    """The root spec under `docs/specs/` passes `check`, `analyse`, and `parse` in process."""
    mod = _load_spec_gate_module()
    cfg = mod.load_config(SPEC_GATE_CONFIG)

    spec_files = sorted(SPECS_DIR.rglob("*.allium"))
    assert spec_files == [ROOT_SPEC], f"expected one root spec {ROOT_SPEC}, got {spec_files}"

    check_report, analyse_report = _assert_specs_pass_in_process(
        [REPO_ROOT / cfg.specs_dir],
        fail_on=cfg.fail_on,
        fail_on_findings=cfg.fail_on_findings,
    )
    assert len(check_report.files) == 1
    assert len(analyse_report.files) == 1

    # Also exercise alliumpy.parse and Diagnostic from 3.6.1.
    parsed_diags = alliumpy.parse(ROOT_SPEC.read_text(encoding="utf-8"))
    assert parsed_diags == []

    broken_diags = alliumpy.parse(_ERROR_SPEC)
    assert broken_diags
    assert all(isinstance(diag, alliumpy.Diagnostic) for diag in broken_diags)
    assert any(
        diag.severity == "error" and diag.line >= 1 and diag.col >= 1 for diag in broken_diags
    )


def test_in_process_gate_allows_info_and_rejects_violations(tmp_path: Path) -> None:
    """In-process gate passes info-only specs and fails on warnings, errors, findings, crashes."""
    mod = _load_spec_gate_module()
    cfg = mod.load_config(SPEC_GATE_CONFIG)

    # Info-only diagnostic passes under the shared threshold ("warning").
    info_dir = tmp_path / "info"
    info_file = _write_text(info_dir / "info.allium", _INFO_ONLY_SPEC)
    info_check, info_analyse = _assert_specs_pass_in_process(
        [info_dir],
        fail_on=cfg.fail_on,
        fail_on_findings=cfg.fail_on_findings,
    )
    assert any(d.severity == "info" for f in info_check.files for d in f.diagnostics)
    assert all(not f.findings for f in info_analyse.files)
    assert Path(info_check.files[0].spec_file).resolve() == info_file.resolve()

    # Tightening threshold to "info" fails the exact same info-only fixture.
    with pytest.raises(AssertionError, match="at or above 'info'"):
        _assert_specs_pass_in_process([info_dir], fail_on="info", fail_on_findings=True)

    # Warning diagnostic fails.
    warn_dir = tmp_path / "warning"
    _write_text(warn_dir / "warning.allium", _WARNING_SPEC)
    with pytest.raises(AssertionError, match="exited 1"):
        _assert_specs_pass_in_process(
            [warn_dir],
            fail_on=cfg.fail_on,
            fail_on_findings=cfg.fail_on_findings,
        )
    warn_check = alliumpy.check([str(warn_dir)])
    warn_analyse = alliumpy.analyse([str(warn_dir)])
    with pytest.raises(AssertionError, match="at or above 'warning'"):
        _assert_policy_passes(
            warn_check,
            warn_analyse,
            fail_on=cfg.fail_on,
            fail_on_findings=cfg.fail_on_findings,
        )
    # Policy helper honours threshold: "error" accepts the warning-only report.
    _assert_policy_passes(warn_check, warn_analyse, fail_on="error", fail_on_findings=True)

    # Empty `external entity X {}` placeholder raises a warning and fails.
    ext_dir = tmp_path / "external_placeholder"
    _write_text(ext_dir / "placeholder.allium", _EMPTY_EXTERNAL_ENTITY_SPEC)
    with pytest.raises(AssertionError, match="exited 1"):
        _assert_specs_pass_in_process(
            [ext_dir],
            fail_on=cfg.fail_on,
            fail_on_findings=cfg.fail_on_findings,
        )

    # Syntax error fails.
    err_dir = tmp_path / "error"
    _write_text(err_dir / "error.allium", _ERROR_SPEC)
    with pytest.raises(AssertionError, match="exited 1"):
        _assert_specs_pass_in_process(
            [err_dir],
            fail_on=cfg.fail_on,
            fail_on_findings=cfg.fail_on_findings,
        )

    # Analyse finding (with zero diagnostics) fails.
    finding_dir = tmp_path / "finding"
    _write_text(finding_dir / "finding.allium", _FINDING_ONLY_SPEC)
    with pytest.raises(AssertionError, match="exited 1"):
        _assert_specs_pass_in_process(
            [finding_dir],
            fail_on=cfg.fail_on,
            fail_on_findings=cfg.fail_on_findings,
        )
    finding_check = alliumpy.check([str(finding_dir)])
    finding_analyse = alliumpy.analyse([str(finding_dir)])
    assert finding_check.status == EXIT_PASSED
    assert finding_analyse.status == EXIT_FAILED
    with pytest.raises(AssertionError, match="reported findings"):
        _assert_policy_passes(
            finding_check,
            finding_analyse,
            fail_on=cfg.fail_on,
            fail_on_findings=cfg.fail_on_findings,
        )

    # Upstream parser panic raises AlliumError and fails the test.
    crash_dir = tmp_path / "crash"
    _write_text(crash_dir / "crash.allium", _CRASHING_SPEC)
    with pytest.raises(alliumpy.AlliumError, match="panicked"):
        _assert_specs_pass_in_process(
            [crash_dir],
            fail_on=cfg.fail_on,
            fail_on_findings=cfg.fail_on_findings,
        )


def test_in_process_gate_fails_on_empty_folder_unreadable_spec_and_unsearchable_dir(
    tmp_path: Path,
) -> None:
    """In-process check fails on empty folders, unreadable files, and unsearchable directories."""
    mod = _load_spec_gate_module()
    cfg = mod.load_config(SPEC_GATE_CONFIG)

    # 1. Empty spec folder fails through status 2 and stderr.
    empty_dir = _make_dir(tmp_path / "empty")
    empty_report = alliumpy.check([str(empty_dir)])
    assert empty_report.status == EXIT_USAGE
    assert empty_report.files == []
    assert "No .allium files found." in empty_report.stderr
    with pytest.raises(AssertionError, match="exited 2"):
        _assert_specs_pass_in_process(
            [empty_dir],
            fail_on=cfg.fail_on,
            fail_on_findings=cfg.fail_on_findings,
        )

    # 2. Unreadable spec file (alone and alongside a clean spec) fails through status 1 and stderr.
    unreadable_only = tmp_path / "unreadable_only"
    unreadable_file = _write_text(unreadable_only / "secret.allium", _CLEAN_SPEC)
    mixed_dir = tmp_path / "mixed"
    _write_text(mixed_dir / "healthy.allium", _CLEAN_SPEC)
    mixed_unreadable = _write_text(mixed_dir / "unreadable.allium", _CLEAN_SPEC)
    unsearchable_parent = tmp_path / "unsearchable_parent"
    _write_text(unsearchable_parent / "healthy.allium", _CLEAN_SPEC)
    locked_dir = _make_dir(unsearchable_parent / "locked")
    _write_text(locked_dir / "hidden.allium", _CLEAN_SPEC)

    _chmod_path(unreadable_file, 0o000)
    _chmod_path(mixed_unreadable, 0o000)
    _chmod_path(locked_dir, 0o000)
    try:
        with pytest.raises(AssertionError, match="exited 1"):
            _assert_specs_pass_in_process(
                [unreadable_only],
                fail_on=cfg.fail_on,
                fail_on_findings=cfg.fail_on_findings,
            )
        with pytest.raises(AssertionError, match="exited 1"):
            _assert_specs_pass_in_process(
                [mixed_dir],
                fail_on=cfg.fail_on,
                fail_on_findings=cfg.fail_on_findings,
            )
        # Upstream silently skips unsearchable dirs, so disk discovery catches it.
        with pytest.raises(PermissionError):
            _assert_specs_pass_in_process(
                [unsearchable_parent],
                fail_on=cfg.fail_on,
                fail_on_findings=cfg.fail_on_findings,
            )
    finally:
        _chmod_path(unreadable_file, 0o600)
        _chmod_path(mixed_unreadable, 0o600)
        _chmod_path(locked_dir, 0o700)


# -------------------------------------------- shared threshold & version pin ---


def test_alliumpy_versions_match_single_record_and_exact_dev_pin(tmp_path: Path) -> None:
    """`ALLIUM_VERSION`, installed distribution version, and `pyproject.toml` match one record."""
    mod = _load_spec_gate_module()
    cfg = mod.load_config(SPEC_GATE_CONFIG)
    _verify_alliumpy_versions(SPEC_GATE_CONFIG)

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    runtime_deps: list[str] = list(pyproject["project"]["dependencies"])
    assert not any(dep.lower().startswith("alliumpy") for dep in runtime_deps)
    assert not importlib.metadata.requires("transect-firth")

    dev_deps: list[str] = [
        item for item in pyproject["dependency-groups"]["dev"] if isinstance(item, str)
    ]
    exact_pin = f"alliumpy=={cfg.distribution_version}"
    assert exact_pin in dev_deps, f"expected exact pin {exact_pin!r} in dev group: {dev_deps}"
    assert ".post" in cfg.distribution_version

    # Positive controls: mutating either recorded version in a throwaway copy fails verification.
    config_text = SPEC_GATE_CONFIG.read_text(encoding="utf-8")
    stale_dist = _write_text(
        tmp_path / "stale-dist.toml",
        config_text.replace(cfg.distribution_version, "0.0.0.post99", 1),
    )
    with pytest.raises(AssertionError, match="installed alliumpy version"):
        _verify_alliumpy_versions(stale_dist)

    stale_upstream = _write_text(
        tmp_path / "stale-upstream.toml",
        config_text.replace(
            f'allium_version = "{cfg.allium_version}"',
            'allium_version = "0.0.0"',
        ),
    )
    with pytest.raises(AssertionError, match=r"alliumpy\.ALLIUM_VERSION"):
        _verify_alliumpy_versions(stale_upstream)


def test_shared_threshold_controls_both_recipe_and_in_process_policy(tmp_path: Path) -> None:
    """Editing `fail_on` in one `spec-gate.toml` updates both CLI args and in-process checks."""
    mod = _load_spec_gate_module()
    base_text = SPEC_GATE_CONFIG.read_text(encoding="utf-8")

    # Default repo config explicitly passes --fail-on <threshold> and --fail-on-findings.
    repo_cfg = mod.load_config(SPEC_GATE_CONFIG)
    default_cmd = mod.build_gate_command(
        "/bin/alliumpy",
        repo_cfg,
        [],
        output_format="text",
    )
    assert default_cmd == [
        "/bin/alliumpy",
        "gate",
        "--fail-on",
        repo_cfg.fail_on,
        "--fail-on-findings",
        "--format",
        "text",
        "--",
        repo_cfg.specs_dir,
    ]

    info_cfg_path = _write_text(
        tmp_path / "info.toml",
        base_text.replace('fail_on = "warning"', 'fail_on = "info"', 1),
    )
    info_cfg = mod.load_config(info_cfg_path)
    info_cmd = mod.build_gate_command(
        "/bin/alliumpy",
        info_cfg,
        ["custom/spec.allium"],
        output_format="github",
    )
    assert info_cmd[2:8] == ["--fail-on", "info", "--fail-on-findings", "--format", "github", "--"]
    assert info_cmd[8:] == ["custom/spec.allium"]

    info_dir = tmp_path / "info_spec"
    _write_text(info_dir / "info.allium", _INFO_ONLY_SPEC)
    info_check = alliumpy.check([str(info_dir)])
    info_analyse = alliumpy.analyse([str(info_dir)])
    _assert_policy_passes(
        info_check,
        info_analyse,
        fail_on=repo_cfg.fail_on,
        fail_on_findings=repo_cfg.fail_on_findings,
    )
    with pytest.raises(AssertionError, match="at or above 'info'"):
        _assert_policy_passes(
            info_check,
            info_analyse,
            fail_on=info_cfg.fail_on,
            fail_on_findings=info_cfg.fail_on_findings,
        )


def test_justfile_spec_gate_is_offline_and_included_in_check() -> None:
    """`Justfile` defines offline `spec-gate *paths` and runs it in `just check`."""
    just_text = (REPO_ROOT / "Justfile").read_text(encoding="utf-8")
    lines = just_text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("spec-gate "))
    recipe_lines: list[str] = []
    for line in lines[start + 1 :]:
        if line and not line[0].isspace():
            break
        if line.strip():
            recipe_lines.append(line.strip())

    assert len(recipe_lines) == 1, f"expected single passthrough command: {recipe_lines}"
    cmd = recipe_lines[0]
    assert "--frozen" in cmd.split()
    assert "--offline" in cmd.split()
    assert "scripts/spec_gate.py" in cmd

    check_start = next(i for i, line in enumerate(lines) if line.startswith("check:"))
    check_block = "\n".join(lines[check_start:])
    assert re.search(r"\bspec-gate\b", check_block) is not None


# ----------------------------------------- `just spec-gate` CLI & statuses ---


@pytest.mark.anyio
async def test_just_spec_gate_passes_on_repo_and_switches_output_format(tmp_path: Path) -> None:
    """`just spec-gate` passes on `docs/specs/` and switches `--format` on `GITHUB_ACTIONS`."""
    # Default text output locally.
    local_res = await _run_just_spec_gate(github_actions=None)
    assert local_res.returncode == EXIT_PASSED, local_res.stdout + local_res.stderr
    assert ": passed" in local_res.stdout
    assert "::warning" not in local_res.stdout
    assert "::error" not in local_res.stdout

    # Warning fixture: text locally (and with GITHUB_ACTIONS=false), annotations under Actions.
    warn_file = _write_text(tmp_path / "warning.allium", _WARNING_SPEC)
    text_warn = await _run_just_spec_gate(warn_file, github_actions=None)
    assert text_warn.returncode == EXIT_FAILED
    assert ": warning: " in text_warn.stdout
    assert "::warning" not in text_warn.stdout

    false_warn = await _run_just_spec_gate(warn_file, github_actions="false")
    assert false_warn.returncode == EXIT_FAILED
    assert ": warning: " in false_warn.stdout
    assert "::warning" not in false_warn.stdout

    gh_warn = await _run_just_spec_gate(warn_file, github_actions="true")
    assert gh_warn.returncode == EXIT_FAILED
    assert "::warning " in gh_warn.stdout
    assert f"file={warn_file}" in gh_warn.stdout

    # Finding fixture: annotations report findings as ::error because --fail-on-findings is on.
    finding_file = _write_text(tmp_path / "finding.allium", _FINDING_ONLY_SPEC)
    gh_finding = await _run_just_spec_gate(finding_file, github_actions="true")
    assert gh_finding.returncode == EXIT_FAILED
    assert f"::error file={finding_file}::finding " in gh_finding.stdout


@pytest.mark.anyio
async def test_just_spec_gate_passes_exit_statuses_through_unmasked(tmp_path: Path) -> None:
    """`just spec-gate` passes exit statuses 0, 1, 2, and 3 through unmasked."""
    # Status 0: info-only spec passes under shared threshold ("warning").
    info_file = _write_text(tmp_path / "info.allium", _INFO_ONLY_SPEC)
    info_res = await _run_just_spec_gate(info_file)
    assert info_res.returncode == EXIT_PASSED, info_res.stdout + info_res.stderr
    assert ": info: " in info_res.stdout
    assert ": passed" in info_res.stdout

    # Status 2: folder with no .allium file.
    empty_dir = _make_dir(tmp_path / "empty")
    empty_res = await _run_just_spec_gate(empty_dir)
    assert empty_res.returncode == EXIT_USAGE, empty_res.stdout + empty_res.stderr
    assert "No .allium files found." in empty_res.stderr

    # Status 1: warning, empty external entity placeholder, and analyse finding.
    for name, body in (
        ("warning.allium", _WARNING_SPEC),
        ("external.allium", _EMPTY_EXTERNAL_ENTITY_SPEC),
        ("finding.allium", _FINDING_ONLY_SPEC),
    ):
        fixture = _write_text(tmp_path / name, body)
        res = await _run_just_spec_gate(fixture)
        assert res.returncode == EXIT_FAILED, f"{name}: {res.stdout}\n{res.stderr}"

    # Status 3: input that panics upstream allium-parser 3.6.1.
    crash_dir = tmp_path / "crash"
    _write_text(crash_dir / "crash.allium", _CRASHING_SPEC)
    crash_res = await _run_just_spec_gate(crash_dir)
    assert crash_res.returncode == EXIT_NO_REPORT, crash_res.stdout + crash_res.stderr
    assert "panicked" in crash_res.stderr


@pytest.mark.anyio
async def test_just_spec_gate_exits_1_on_unreadable_file_and_unsearchable_dir(
    tmp_path: Path,
) -> None:
    """`just spec-gate` exits 1 on unreadable spec files and unsearchable directories."""
    unreadable_dir = tmp_path / "unreadable_copy"
    unreadable_spec = _write_text(unreadable_dir / "unreadable.allium", _CLEAN_SPEC)
    unsearchable_only = _make_dir(tmp_path / "unsearchable_only")
    unsearchable_mixed = tmp_path / "unsearchable_mixed"
    _write_text(unsearchable_mixed / "healthy.allium", _CLEAN_SPEC)
    locked_subdir = _make_dir(unsearchable_mixed / "locked")

    _chmod_path(unreadable_spec, 0o000)
    _chmod_path(unsearchable_only, 0o000)
    _chmod_path(locked_subdir, 0o000)
    try:
        res_unreadable = await _run_just_spec_gate(unreadable_dir)
        assert res_unreadable.returncode == EXIT_FAILED, (
            res_unreadable.stdout + res_unreadable.stderr
        )
        assert "1 unreadable: failed" in res_unreadable.stdout

        res_unsearchable_only = await _run_just_spec_gate(unsearchable_only)
        assert res_unsearchable_only.returncode == EXIT_FAILED, (
            res_unsearchable_only.stdout + res_unsearchable_only.stderr
        )
        assert "cannot be searched" in res_unsearchable_only.stderr

        res_unsearchable_mixed = await _run_just_spec_gate(unsearchable_mixed)
        assert res_unsearchable_mixed.returncode == EXIT_FAILED, (
            res_unsearchable_mixed.stdout + res_unsearchable_mixed.stderr
        )
        assert "cannot be searched" in res_unsearchable_mixed.stderr
    finally:
        _chmod_path(unreadable_spec, 0o600)
        _chmod_path(unsearchable_only, 0o700)
        _chmod_path(locked_subdir, 0o700)


# ------------------------------------ prek hook & no vendored Allium skills ---


@pytest.mark.anyio
async def test_prek_spec_gate_hook_fires_on_allium_commit(tmp_path: Path) -> None:
    """The local `spec-gate` prek hook blocks a broken `.allium` commit and passes once fixed."""
    repo = _prepare_hook_test_repo(tmp_path / "hook-repo")
    await run_git(repo, "init")

    sync_proc = await anyio.run_process(
        [_uv_bin(), "sync", "--locked", "--offline", "--quiet"],
        cwd=repo,
        env=isolated_git_env({"UV_PROJECT_ENVIRONMENT": str(repo / ".venv")}),
        check=False,
    )
    assert sync_proc.returncode == EXIT_PASSED, sync_proc.stderr.decode("utf-8", errors="replace")

    await run_git(repo, "add", "-A")
    await run_git(repo, "commit", "--no-verify", "-m", "initial")

    install_proc = await anyio.run_process(
        [sys.executable, str(repo / "scripts" / "install_hooks.py"), "--skip-prepare"],
        cwd=repo,
        env=isolated_git_env(strip_virtual_env=True),
        check=False,
    )
    assert install_proc.returncode == EXIT_PASSED, install_proc.stdout.decode(
        "utf-8", errors="replace"
    ) + install_proc.stderr.decode("utf-8", errors="replace")

    just_dir = str(Path(_just_bin()).parent)
    commit_env = {"PATH": f"{just_dir}{os.pathsep}{os.environ.get('PATH', '')}"}

    # 1. Staging a `.allium` file with a warning triggers `spec-gate` and blocks the commit.
    broken_spec = _write_text(repo / "docs" / "specs" / "extra.allium", _WARNING_SPEC)
    await run_git(repo, "add", "docs/specs/extra.allium")
    blocked = await run_git(
        repo,
        "commit",
        "-m",
        "add warning spec",
        check_ok=False,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    blocked_output = blocked.stdout + blocked.stderr
    assert blocked.returncode != EXIT_PASSED, blocked_output
    assert "Allium spec gate" in blocked_output
    assert "UnusedValue" in blocked_output

    # 2. Fixing the `.allium` file lets `spec-gate` pass and the commit succeed.
    _write_text(broken_spec, _CLEAN_SPEC)
    await run_git(repo, "add", "docs/specs/extra.allium")
    passed = await run_git(
        repo,
        "commit",
        "-m",
        "add clean spec",
        check_ok=True,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    assert "Allium spec gate" in (passed.stdout + passed.stderr)

    # 3. An untracked draft `.allium` holding a fake token is caught with redacted output before
    # `alliumpy gate` can echo the entity identifier.
    fake_token, token_body = _make_fake_github_token(
        ("7Q4m", "K9xW", "2pL6", "nR8v", "T5bY", "3cZ1", "dF0h", "J4sK", "8uM2"),
    )
    draft_spec = _write_text(
        repo / "docs" / "specs" / "draft_leak.allium",
        f"-- allium: 3\nentity {fake_token} {{}}\n",
    )
    _write_text(broken_spec, _CLEAN_SPEC + "\n-- trigger commit hook\n")
    await run_git(repo, "add", "docs/specs/extra.allium")
    leaked_blocked = await run_git(
        repo,
        "commit",
        "-m",
        "commit with untracked secret spec",
        check_ok=False,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    leaked_output = leaked_blocked.stdout + leaked_blocked.stderr
    assert leaked_blocked.returncode != EXIT_PASSED, leaked_output
    assert fake_token not in leaked_output
    assert token_body not in leaked_output
    await anyio.Path(draft_spec).unlink()


def test_no_allium_agent_skills_are_vendored() -> None:
    """No Allium agent skills are vendored anywhere in the repository."""
    for skill_dir in (REPO_ROOT / ".agents" / "skills", REPO_ROOT / ".claude" / "skills"):
        assert not skill_dir.exists(), f"unexpected vendored skills directory: {skill_dir}"

    stray = [
        path.relative_to(REPO_ROOT).as_posix()
        for path in REPO_ROOT.rglob("*")
        if ".git" not in path.parts
        and ".venv" not in path.parts
        and "ai_tmp" not in path.parts
        and (
            path.name == "SKILL.md"
            or ("allium" in path.name.lower() and "skill" in path.name.lower())
        )
    ]
    assert stray == [], f"unexpected vendored skill file(s): {stray}"
