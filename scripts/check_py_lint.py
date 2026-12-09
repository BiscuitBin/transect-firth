# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Verify ruff config integrity, forbidden suppressions, root discovery, and positive controls."""

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent

REQUIRED_ROOT_FILES: tuple[str, ...] = (
    "src/transect_firth/__init__.py",
    "src/transect_firth/cli.py",
    "tests/test_async.py",
    "scripts/check.py",
)

COPYRIGHT_FIXTURES: tuple[str, ...] = (
    "copyright_missing.py",
    "copyright_wrong_holder.py",
    "copyright_missing_spdx.py",
    "copyright_in_docstring.py",
)

BANNED_API_FIXTURES: tuple[tuple[str, str], ...] = (
    ("banned_asyncio.py", "asyncio"),
    ("banned_trio.py", "trio"),
    ("banned_threading.py", "threading"),
    ("banned_underscore_thread.py", "_thread"),
    ("banned_concurrent_futures.py", "concurrent.futures"),
    ("banned_concurrent_interpreters.py", "concurrent.interpreters"),
    ("banned_multiprocessing.py", "multiprocessing"),
    ("banned_subprocess.py", "subprocess"),
    ("banned_os_fork.py", "os.fork"),
    ("banned_os_forkpty.py", "os.forkpty"),
    ("banned_os_system.py", "os.system"),
    ("banned_os_popen.py", "os.popen"),
    ("banned_os_spawnl.py", "os.spawnl"),
    ("banned_os_spawnle.py", "os.spawnle"),
    ("banned_os_spawnlp.py", "os.spawnlp"),
    ("banned_os_spawnlpe.py", "os.spawnlpe"),
    ("banned_os_spawnv.py", "os.spawnv"),
    ("banned_os_spawnve.py", "os.spawnve"),
    ("banned_os_spawnvp.py", "os.spawnvp"),
    ("banned_os_spawnvpe.py", "os.spawnvpe"),
    ("banned_os_posix_spawn.py", "os.posix_spawn"),
    ("banned_os_posix_spawnp.py", "os.posix_spawnp"),
    ("banned_pty_fork.py", "pty.fork"),
    ("banned_pty_spawn.py", "pty.spawn"),
    ("banned_unittest.py", "unittest"),
    ("banned_unittest_mock.py", "unittest.mock"),
    ("banned_mock.py", "mock"),
    ("banned_pytest_mock.py", "pytest_mock"),
    ("banned_asynctest.py", "asynctest"),
    ("banned_httpx.py", "httpx"),
    ("banned_respx.py", "respx"),
)

PYTHON_SUFFIXES: frozenset[str] = frozenset({".py", ".pyi", ".pyw"})
PRUNED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "ai_tmp",
        "build",
        "dist",
        "node_modules",
        "target",
    }
)

PROTECTED_SELECTORS: frozenset[str] = frozenset(
    {
        "all",
        "banned-api",
        "cpy",
        "cpy0",
        "cpy00",
        "cpy001",
        "missing-copyright-notice",
        "pedantic",
        "restriction",
        "tid",
        "tid2",
        "tid25",
        "tid251",
    }
)

_RUFF_BRACKET_DIRECTIVE_RE = re.compile(
    r"#\s*ruff\s*:\s*(?P<kind>ignore|file-ignore|disable)\s*\[\s*(?P<body>[^\]]*)\s*\]",
    re.IGNORECASE,
)
_NOQA_DIRECTIVE_RE = re.compile(
    r"#\s*(?:(?P<tool>ruff|flake8)\s*:\s*)?noqa\b(?P<after>[^\r\n#]*)",
    re.IGNORECASE,
)
_NOQA_SELECTOR_RE = re.compile(
    r"^(?:[A-Z]{1,6}[0-9]{1,4}|TID|TID2|TID25|CPY|CPY0|CPY00|ALL"
    r"|banned-api|missing-copyright-notice|pedantic|restriction)$",
    re.IGNORECASE,
)


def is_protected_selector(selector: str) -> bool:
    """Return whether a ruff selector suppresses `banned-api` or `missing-copyright-notice`.

    Returns:
        `True` if `selector` names `TID251`, `CPY001`, either rule name, or a covering prefix.
    """
    return selector.strip().lower() in PROTECTED_SELECTORS


def _require_ruff() -> str:
    """Resolve the ruff executable living beside the active Python interpreter.

    Returns:
        Absolute path to `ruff`.

    Raises:
        RuntimeError: If `ruff` cannot be found.
    """
    resolved = shutil.which("ruff", path=str(Path(sys.executable).parent))
    if resolved is None:
        resolved = shutil.which("ruff")
    if resolved is None:
        msg = "py-lint: ruff executable not found"
        raise RuntimeError(msg)
    return str(Path(resolved).resolve())


def _extract_forbidden_comment_directives(comment: str) -> list[str]:
    """Return human-readable descriptions of any forbidden suppression in `comment`.

    Covers `# noqa`, `# flake8: noqa`, `# ruff: noqa`, `# ruff: ignore[...]`,
    `# ruff: file-ignore[...]`, and `# ruff: disable[...]`, including secondary directives
    embedded later in the same comment line.

    Returns:
        List of forbidden suppression descriptions found in `comment`.
    """
    findings: list[str] = []

    for match in _RUFF_BRACKET_DIRECTIVE_RE.finditer(comment):
        kind = match.group("kind").lower()
        body = match.group("body")
        tokens = [part.strip() for part in body.replace(",", " ").split() if part.strip()]
        bad = [tok for tok in tokens if is_protected_selector(tok)]
        if bad:
            findings.append(f"ruff: {kind}[{', '.join(bad)}]")

    for match in _NOQA_DIRECTIVE_RE.finditer(comment):
        tool = match.group("tool")
        prefix = f"{tool.lower()}: noqa" if tool else "noqa"
        after = match.group("after")
        stripped = after.lstrip()
        if not stripped.startswith(":"):
            findings.append(f"blanket {prefix}")
            continue
        rest = stripped[1:].strip()
        codes: list[str] = []
        for raw_part in rest.replace(",", " ").split():
            part = raw_part.strip()
            if not _NOQA_SELECTOR_RE.match(part):
                break
            codes.append(part)
        if not codes:
            findings.append(f"blanket {prefix}:")
            continue
        bad = [code for code in codes if is_protected_selector(code)]
        if bad:
            findings.append(f"{prefix}: {', '.join(bad)}")

    return findings


def check_forbidden_suppressions(paths: Iterable[Path], repo_root: Path) -> list[str]:
    """Fail if any Python comment suppresses `banned-api` (TID251) or `CPY001`.

    Returns:
        List of violation messages; empty if clean.
    """
    errors: list[str] = []
    resolved_root = repo_root.resolve()
    for path in paths:
        try:
            display = path.resolve().relative_to(resolved_root).as_posix()
        except ValueError:
            display = str(path)
        with tokenize.open(path) as handle:
            for token in tokenize.generate_tokens(handle.readline):
                if token.type != tokenize.COMMENT:
                    continue
                for finding in _extract_forbidden_comment_directives(token.string):
                    line = token.start[0]
                    errors.append(
                        f"{display}:{line}: suppression '{finding}' of banned-api/CPY001 is "
                        "forbidden"
                    )
    return errors


def iter_config_selectors(config_data: dict[str, object]) -> list[tuple[str, str]]:
    """Collect `(location, selector)` pairs from ignore and per-file-ignores tables.

    Returns:
        List of `(toml_section_path, selector)` tuples.
    """
    entries: list[tuple[str, str]] = []
    scopes: list[tuple[str, dict[str, object]]] = [("", config_data)]
    lint = config_data.get("lint")
    if isinstance(lint, dict):
        scopes.append(("lint.", lint))

    for prefix, table in scopes:
        for key in ("ignore", "extend-ignore"):
            raw = table.get(key)
            if isinstance(raw, list):
                entries.extend(
                    (f"{prefix}{key}", str(item)) for item in raw if isinstance(item, str)
                )
        for key in ("per-file-ignores", "extend-per-file-ignores"):
            raw_map = table.get(key)
            if isinstance(raw_map, dict):
                for pattern, selectors in raw_map.items():
                    if isinstance(selectors, list):
                        entries.extend(
                            (f'{prefix}{key}."{pattern}"', str(item))
                            for item in selectors
                            if isinstance(item, str)
                        )
    return entries


def _walk_repo_files(repo_root: Path) -> list[Path]:
    """Walk `repo_root` skipping VCS, virtualenv, cache, and build directories.

    Follows directory symlinks safely using `(st_dev, st_ino)` cycle detection so a
    symlinked directory cannot hide a nested Ruff config.

    Returns:
        Sorted list of discovered files.
    """
    found: list[Path] = []
    visited_dirs: set[tuple[int, int]] = set()
    root_stat = repo_root.stat()
    visited_dirs.add((root_stat.st_dev, root_stat.st_ino))
    stack = [repo_root]
    while stack:
        current = stack.pop()
        for child in sorted(current.iterdir()):
            if child.is_dir():
                if child.name in PRUNED_DIRS:
                    continue
                try:
                    st = child.stat()
                except OSError:
                    continue
                dir_id = (st.st_dev, st.st_ino)
                if dir_id not in visited_dirs:
                    visited_dirs.add(dir_id)
                    stack.append(child)
            elif child.is_file() or child.is_symlink():
                found.append(child)
    return sorted(found)


def _validate_root_ruff_invariants(data: dict[str, object]) -> list[str]:
    """Ensure root `ruff.toml` keeps `ALL`, preview, gitignore respect, and no lint-level excludes.

    Returns:
        List of invariant violations for `ruff.toml`.
    """
    errors: list[str] = []
    if data.get("respect-gitignore") is False:
        errors.append("py-lint: ruff.toml must not set respect-gitignore = false")
    if data.get("force-exclude") is True:
        errors.append("py-lint: ruff.toml must keep force-exclude at its false default")
    if data.get("explicit-preview-rules") is True:
        errors.append("py-lint: ruff.toml must not set explicit-preview-rules = true")
    lint = data.get("lint")
    if not isinstance(lint, dict):
        return [*errors, "py-lint: ruff.toml is missing the [lint] table"]
    if lint.get("select") != ["ALL"]:
        errors.append(
            f"py-lint: ruff.toml [lint].select must be ['ALL'], got {lint.get('select')!r}"
        )
    if lint.get("preview") is not True:
        errors.append("py-lint: ruff.toml [lint].preview must be true")
    if lint.get("explicit-preview-rules") is True:
        errors.append("py-lint: ruff.toml must not set [lint].explicit-preview-rules = true")
    errors.extend(
        f"py-lint: ruff.toml must not set [lint].{key} ({lint.get(key)!r}); "
        "use top-level extend-exclude so --show-files matches lint coverage"
        for key in ("exclude", "extend-exclude")
        if key in lint
    )
    return errors


_SCRIPTS_FORBIDDEN_TOP_KEYS: frozenset[str] = frozenset(
    {
        "exclude",
        "explicit-preview-rules",
        "extend-exclude",
        "force-exclude",
        "preview",
        "respect-gitignore",
        "select",
    }
)
_SCRIPTS_FORBIDDEN_LINT_KEYS: frozenset[str] = frozenset(
    {
        "exclude",
        "explicit-preview-rules",
        "extend-exclude",
        "extend-select",
        "flake8-copyright",
        "preview",
        "select",
    }
)


def _validate_scripts_ruff_invariants(data: dict[str, object]) -> list[str]:
    """Ensure `scripts/ruff.toml` extends root and does not weaken lint selection or preview.

    Returns:
        List of invariant violations for `scripts/ruff.toml`.
    """
    errors: list[str] = []
    if data.get("extend") != "../ruff.toml":
        errors.append(
            "py-lint: scripts/ruff.toml must set extend = '../ruff.toml', "
            f"got {data.get('extend')!r}"
        )
    errors.extend(
        f"py-lint: scripts/ruff.toml must not override top-level key {key!r}"
        for key in sorted(_SCRIPTS_FORBIDDEN_TOP_KEYS)
        if key in data
    )
    lint = data.get("lint")
    if isinstance(lint, dict):
        errors.extend(
            f"py-lint: scripts/ruff.toml must not override [lint].{key}"
            for key in sorted(_SCRIPTS_FORBIDDEN_LINT_KEYS)
            if key in lint
        )
    return errors


def _scan_repo_config_files(resolved_root: Path) -> tuple[dict[str, Path], list[str]]:
    found_rels: dict[str, Path] = {}
    errors: list[str] = []
    for path in _walk_repo_files(resolved_root):
        rel = path.relative_to(resolved_root).as_posix()
        if path.suffix.lower() == ".ipynb":
            errors.append(f"py-lint: forbidden Jupyter notebook file {rel}")
        elif path.name in {"ruff.toml", ".ruff.toml"}:
            found_rels[rel] = path
        elif path.name == "pyproject.toml":
            try:
                pyproject_data = tomllib.loads(path.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError) as exc:
                errors.append(f"py-lint: failed to parse {rel}: {exc}")
                continue
            tool = pyproject_data.get("tool")
            if isinstance(tool, dict) and "ruff" in tool:
                errors.append(f"py-lint: forbidden [tool.ruff] table in {rel}")
    return found_rels, errors


def check_ruff_configs(repo_root: Path) -> list[str]:
    """Verify Ruff configs, forbid `.ipynb` files, and reject protected-rule suppressions.

    Returns:
        List of configuration error messages; empty if clean.
    """
    resolved_root = repo_root.resolve()
    expected_rels = {"ruff.toml", "scripts/ruff.toml"}
    found_rels, errors = _scan_repo_config_files(resolved_root)

    errors.extend(
        f"py-lint: unexpected ruff configuration file {extra}"
        for extra in sorted(set(found_rels) - expected_rels)
    )
    errors.extend(
        f"py-lint: missing expected ruff configuration file {missing}"
        for missing in sorted(expected_rels - set(found_rels))
    )

    for rel in sorted(set(found_rels) & expected_rels):
        cfg_path = found_rels[rel]
        try:
            data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            errors.append(f"py-lint: failed to parse {rel}: {exc}")
            continue
        if rel == "ruff.toml":
            errors.extend(_validate_root_ruff_invariants(data))
        elif rel == "scripts/ruff.toml":
            errors.extend(_validate_scripts_ruff_invariants(data))
        errors.extend(
            f"py-lint: {rel} silences protected rule via {location}: {selector!r}"
            for location, selector in iter_config_selectors(data)
            if is_protected_selector(selector)
        )

    return errors


def _discover_ruff_files(ruff_bin: str, repo_root: Path) -> tuple[list[str], set[Path]]:
    """Return any discovery errors and the resolved files from `ruff check --show-files .`.

    Returns:
        Tuple of `(errors, discovered_resolved_paths)`.
    """
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved ruff executable, fixed args, no shell
        [ruff_bin, "check", "--show-files", "."],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stdout + proc.stderr).strip()
        return [
            f"py-lint: ruff check --show-files failed (exit {proc.returncode}): {detail}"
        ], set()

    discovered = {
        Path(line.strip()).resolve() for line in proc.stdout.splitlines() if line.strip()
    }
    return [], discovered


def check_ruff_discovered_files(
    ruff_bin: str,
    repo_root: Path,
    discovered: set[Path] | None = None,
) -> list[str]:
    """Verify `ruff check --show-files .` includes every source root and excludes fixtures.

    Returns:
        List of discovery errors; empty if clean.
    """
    if discovered is None:
        errors, discovered = _discover_ruff_files(ruff_bin, repo_root)
        if errors:
            return errors

    errors = [
        f"py-lint: ruff did not discover required root file {rel}"
        for rel in REQUIRED_ROOT_FILES
        if (repo_root / rel).resolve() not in discovered
    ]

    fixtures_dir = (repo_root / "tests" / "fixtures" / "py-lint-violation").resolve()
    errors.extend(
        f"py-lint: ruff normal discovery unexpectedly included fixture {path.name}"
        for path in sorted(discovered)
        if fixtures_dir in path.parents
    )
    return errors


def _run_ruff_json(
    ruff_bin: str,
    repo_root: Path,
    config_path: Path,
    targets: Iterable[Path],
) -> tuple[int, list[dict[str, object]], str]:
    """Run ruff with `--output-format json` on explicit target path(s).

    Returns:
        Tuple of `(returncode, diagnostics, stderr)`.
    """
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved ruff executable, fixed flags and repo paths, no shell
        [
            ruff_bin,
            "check",
            "--no-cache",
            "--config",
            str(config_path),
            "--output-format",
            "json",
            *(str(target) for target in targets),
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    diagnostics: list[dict[str, object]] = []
    if proc.stdout.strip():
        try:
            loaded = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            err_msg = f"invalid JSON from ruff: {exc}\n{proc.stdout}\n{proc.stderr}"
            return proc.returncode, [], err_msg
        if isinstance(loaded, list):
            diagnostics = [item for item in loaded if isinstance(item, dict)]
    return proc.returncode, diagnostics, proc.stderr


def _check_general_ruff_fixture(ruff_bin: str, repo_root: Path, fixtures_dir: Path) -> list[str]:
    ruff_fixture = fixtures_dir / "ruff.py"
    if not ruff_fixture.is_file():
        return [f"py-lint: missing positive-control fixture {ruff_fixture}"]

    rc, diagnostics, stderr = _run_ruff_json(
        ruff_bin,
        repo_root,
        repo_root / "ruff.toml",
        [ruff_fixture],
    )
    if rc != 1:
        return [
            f"py-lint: expected ruff exit 1 on ruff.py, got {rc}:\n{diagnostics}\n{stderr.strip()}"
        ]

    codes = {str(diag.get("code", "")) for diag in diagnostics}
    errors: list[str] = []
    if "CPY001" in codes:
        errors.append("py-lint: positive-control fixture ruff.py must carry a valid copyright")

    errors.extend(
        f"py-lint: positive control ruff.py did not report {code}"
        for code in ("F401", "E501", "PT009")
        if code not in codes
    )
    return errors


def _check_copyright_fixtures(ruff_bin: str, repo_root: Path, fixtures_dir: Path) -> list[str]:
    errors: list[str] = []
    root_cfg = repo_root / "ruff.toml"
    for name in COPYRIGHT_FIXTURES:
        fixture = fixtures_dir / name
        if not fixture.is_file():
            errors.append(f"py-lint: missing copyright positive-control fixture {fixture}")
            continue
        rc, diagnostics, stderr = _run_ruff_json(ruff_bin, repo_root, root_cfg, [fixture])
        codes = {str(diag.get("code", "")) for diag in diagnostics}
        if rc != 1 or "CPY001" not in codes:
            errors.append(
                f"py-lint: copyright control {name} failed to report CPY001 with exit 1 "
                f"(exit={rc}, codes={sorted(codes)}): {stderr.strip()}"
            )
    return errors


def _load_root_banned_api(repo_root: Path) -> tuple[list[str], dict[str, str]]:
    root_cfg = repo_root / "ruff.toml"
    try:
        data = tomllib.loads(root_cfg.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [f"py-lint: failed to read {root_cfg}: {exc}"], {}
    lint = data.get("lint")
    tidy = lint.get("flake8-tidy-imports") if isinstance(lint, dict) else None
    banned = tidy.get("banned-api") if isinstance(tidy, dict) else None
    if not isinstance(banned, dict):
        return ["py-lint: missing [lint.flake8-tidy-imports.banned-api] in ruff.toml"], {}
    messages: dict[str, str] = {}
    for api, entry in banned.items():
        if isinstance(entry, dict) and isinstance(entry.get("msg"), str):
            messages[str(api)] = entry["msg"]
        else:
            messages[str(api)] = ""
    return [], messages


def _group_diagnostics_by_file(
    diagnostics: list[dict[str, object]],
) -> dict[Path, list[dict[str, object]]]:
    by_file: dict[Path, list[dict[str, object]]] = {}
    for diag in diagnostics:
        filename_val = diag.get("filename")
        if isinstance(filename_val, str):
            by_file.setdefault(Path(filename_val).resolve(), []).append(diag)
    return by_file


def _verify_single_banned_fixture(
    filename: str,
    api: str,
    expected_msg: str,
    file_diags: list[dict[str, object]],
) -> list[str]:
    errors: list[str] = []
    codes = {str(diag.get("code", "")) for diag in file_diags}
    if "CPY001" in codes:
        errors.append(f"py-lint: banned-api fixture {filename} must carry a valid copyright")
    expected_prefix = f"`{api}` is banned"
    matched = any(
        str(diag.get("code", "")) == "TID251"
        and expected_prefix in str(diag.get("message", ""))
        and expected_msg in str(diag.get("message", ""))
        for diag in file_diags
    )
    if not matched:
        summary = [(d.get("code"), d.get("message")) for d in file_diags]
        errors.append(
            f"py-lint: banned-api control {filename} did not report TID251 for `{api}` "
            f"(diagnostics={summary})"
        )
    return errors


def _check_banned_api_fixtures(ruff_bin: str, repo_root: Path, fixtures_dir: Path) -> list[str]:
    cfg_errors, configured_bans = _load_root_banned_api(repo_root)
    if cfg_errors:
        return cfg_errors

    errors: list[str] = []
    fixture_apis = {api for _, api in BANNED_API_FIXTURES}
    configured_apis = set(configured_bans)
    if fixture_apis != configured_apis:
        missing = sorted(configured_apis - fixture_apis)
        extra = sorted(fixture_apis - configured_apis)
        errors.append(
            "py-lint: banned-api fixtures do not match ruff.toml "
            f"(missing={missing}, extra={extra})"
        )

    targets: list[Path] = []
    for filename, _api in BANNED_API_FIXTURES:
        fixture = fixtures_dir / filename
        if fixture.is_file():
            targets.append(fixture)
        else:
            errors.append(f"py-lint: missing banned-api positive-control fixture {fixture}")
    if not targets:
        return errors

    rc, diagnostics, stderr = _run_ruff_json(ruff_bin, repo_root, repo_root / "ruff.toml", targets)
    if rc != 1:
        errors.append(
            f"py-lint: expected ruff exit 1 on banned-api fixtures, got {rc}: {stderr.strip()}"
        )
        return errors

    by_file = _group_diagnostics_by_file(diagnostics)
    for filename, api in BANNED_API_FIXTURES:
        fixture = (fixtures_dir / filename).resolve()
        if not fixture.is_file():
            continue
        errors.extend(
            _verify_single_banned_fixture(
                filename,
                api,
                configured_bans.get(api, ""),
                by_file.get(fixture, []),
            )
        )
    return errors


def _check_scripts_exemption_controls(
    ruff_bin: str,
    repo_root: Path,
    fixtures_dir: Path,
) -> list[str]:
    scripts_cfg = repo_root / "scripts" / "ruff.toml"
    if not scripts_cfg.is_file():
        return [f"py-lint: missing scripts ruff config {scripts_cfg}"]

    subproc_fixture = fixtures_dir / "banned_subprocess.py"
    asyncio_fixture = fixtures_dir / "banned_asyncio.py"
    errors = [
        f"py-lint: missing scripts-exemption fixture {fixture}"
        for fixture in (subproc_fixture, asyncio_fixture)
        if not fixture.is_file()
    ]
    if errors:
        return errors

    sub_rc, sub_diags, sub_err = _run_ruff_json(
        ruff_bin,
        repo_root,
        scripts_cfg,
        [subproc_fixture],
    )
    if sub_rc not in {0, 1}:
        errors.append(
            f"py-lint: scripts/ruff.toml errored on {subproc_fixture.name} "
            f"(exit={sub_rc}): {sub_err.strip()}"
        )
    else:
        sub_tid = [d for d in sub_diags if str(d.get("code", "")) == "TID251"]
        if sub_tid:
            errors.append(
                f"py-lint: scripts/ruff.toml unexpectedly reported TID251 on "
                f"{subproc_fixture.name}: {sub_tid}"
            )

    aio_rc, aio_diags, aio_err = _run_ruff_json(
        ruff_bin,
        repo_root,
        scripts_cfg,
        [asyncio_fixture],
    )
    aio_tid = [
        d
        for d in aio_diags
        if str(d.get("code", "")) == "TID251"
        and "`asyncio` is banned" in str(d.get("message", ""))
    ]
    if aio_rc != 1 or not aio_tid:
        errors.append(
            f"py-lint: scripts/ruff.toml did not report TID251 for `asyncio` on "
            f"{asyncio_fixture.name} (exit={aio_rc}, diags={aio_diags}, err={aio_err.strip()})"
        )

    return errors


def check_directory_lint_catches_each_root(ruff_bin: str, repo_root: Path) -> list[str]:
    """Prove directory-based `ruff check .` catches violations under src, tests, and scripts.

    Copies the repository's `ruff.toml` and `scripts/ruff.toml` into a temporary directory
    outside the worktree and runs directory-based `ruff check --no-cache --output-format json .`
    (with no explicit file arguments or `--config` override) so `[lint].exclude` or over-broad
    exclusions cannot hide any first-party source root.

    Returns:
        List of root-lint control errors; empty if every root fired as expected.
    """
    root_cfg = repo_root / "ruff.toml"
    scripts_cfg = repo_root / "scripts" / "ruff.toml"
    if not root_cfg.is_file() or not scripts_cfg.is_file():
        return [
            "py-lint: cannot run directory root control without ruff.toml and scripts/ruff.toml"
        ]

    probe_src = (
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Directory-based lint positive control."""\n\n'
        "import asyncio\n"
        "import subprocess\n\n"
        "USED: tuple[object, ...] = (asyncio, subprocess)\n"
    )
    clean_init = (
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Minimal package init."""\n'
    )

    with tempfile.TemporaryDirectory(prefix="transect-firth-root-lint-") as raw_tmp:
        tmp = Path(raw_tmp).resolve()
        (tmp / "src" / "transect_firth").mkdir(parents=True)
        (tmp / "tests").mkdir(parents=True)
        (tmp / "scripts").mkdir(parents=True)

        shutil.copy2(root_cfg, tmp / "ruff.toml")
        shutil.copy2(scripts_cfg, tmp / "scripts" / "ruff.toml")
        (tmp / "src" / "transect_firth" / "__init__.py").write_text(clean_init, encoding="utf-8")

        src_probe = (tmp / "src" / "transect_firth" / "root_probe.py").resolve()
        tests_probe = (tmp / "tests" / "test_root_probe.py").resolve()
        scripts_probe = (tmp / "scripts" / "root_probe.py").resolve()
        for probe in (src_probe, tests_probe, scripts_probe):
            probe.write_text(probe_src, encoding="utf-8")

        proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved ruff executable, fixed args, temp dir outside worktree
            [ruff_bin, "check", "--no-cache", "--output-format", "json", "."],
            cwd=tmp,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 1:
            detail = (proc.stdout + proc.stderr).strip()
            msg = (
                f"py-lint: directory-based `ruff check .` expected exit 1, "
                f"got {proc.returncode}: {detail}"
            )
            return [msg]
        try:
            loaded = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            return [f"py-lint: directory-based `ruff check .` emitted invalid JSON: {exc}"]

        diags = (
            [item for item in loaded if isinstance(item, dict)] if isinstance(loaded, list) else []
        )
        by_file = _group_diagnostics_by_file(diags)

        return _verify_root_probe_diagnostics(
            by_file,
            [
                ("src/transect_firth/root_probe.py", src_probe, ("asyncio", "subprocess"), ()),
                ("tests/test_root_probe.py", tests_probe, ("asyncio", "subprocess"), ()),
                ("scripts/root_probe.py", scripts_probe, ("asyncio",), ("subprocess",)),
            ],
        )


def _verify_root_probe_diagnostics(
    by_file: dict[Path, list[dict[str, object]]],
    expectations: list[tuple[str, Path, tuple[str, ...], tuple[str, ...]]],
) -> list[str]:
    errors: list[str] = []
    for label, path, must_ban, must_allow in expectations:
        tid_msgs = [
            str(d.get("message", ""))
            for d in by_file.get(path, [])
            if str(d.get("code", "")) == "TID251"
        ]
        errors.extend(
            f"py-lint: directory-based `ruff check .` did not report TID251 for `{api}` in {label}"
            for api in must_ban
            if not any(f"`{api}` is banned" in msg for msg in tid_msgs)
        )
        errors.extend(
            f"py-lint: directory-based `ruff check .` unexpectedly banned `{api}` in {label}"
            for api in must_allow
            if any(f"`{api}` is banned" in msg for msg in tid_msgs)
        )
    return errors


def check_positive_controls(ruff_bin: str, repo_root: Path) -> list[str]:
    """Verify ruff fails with exit 1 and reports every expected control violation.

    Returns:
        List of positive-control errors; empty if all controls fired as expected.
    """
    fixtures_dir = repo_root / "tests" / "fixtures" / "py-lint-violation"
    return [
        *_check_general_ruff_fixture(ruff_bin, repo_root, fixtures_dir),
        *_check_copyright_fixtures(ruff_bin, repo_root, fixtures_dir),
        *_check_banned_api_fixtures(ruff_bin, repo_root, fixtures_dir),
        *_check_scripts_exemption_controls(ruff_bin, repo_root, fixtures_dir),
        *check_directory_lint_catches_each_root(ruff_bin, repo_root),
    ]


def _ruff_checked_python_files(discovered: set[Path], repo_root: Path) -> list[Path]:
    """Return every Python/stub file Ruff checks plus the positive-control fixtures.

    Returns:
        Sorted list of unique Python file paths to scan for forbidden suppressions.
    """
    candidates = {path for path in discovered if path.suffix in PYTHON_SUFFIXES}
    fixtures_dir = repo_root / "tests" / "fixtures" / "py-lint-violation"
    if fixtures_dir.is_dir():
        candidates.update(
            path.resolve()
            for path in fixtures_dir.rglob("*")
            if path.is_file() and path.suffix in PYTHON_SUFFIXES
        )
    return sorted(candidates)


def _check_discovered_notebooks(discovered: set[Path], repo_root: Path) -> list[str]:
    resolved_root = repo_root.resolve()
    allowed_suffixes = PYTHON_SUFFIXES | {".toml"}
    errors: list[str] = []
    for path in sorted(discovered):
        suffix = path.suffix.lower()
        if suffix in allowed_suffixes:
            continue
        try:
            display = path.resolve().relative_to(resolved_root).as_posix()
        except ValueError:
            display = str(path)
        if suffix == ".ipynb":
            errors.append(f"py-lint: ruff discovered forbidden notebook file {display}")
        else:
            errors.append(
                f"py-lint: ruff discovered unsupported file outside suppression scanner: {display}"
            )
    return errors


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Verify py-lint controls and suppression bans.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run all py-lint guards and exit non-zero on any failure.

    Returns:
        0 if every check passes, 1 on any violation, 2 if ruff is unavailable.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    repo_root: Path = args.repo_root.resolve()
    try:
        ruff_bin = _require_ruff()
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    discovery_errors, discovered = _discover_ruff_files(ruff_bin, repo_root)
    files_to_scan = _ruff_checked_python_files(discovered, repo_root)
    root_errors = (
        [] if discovery_errors else check_ruff_discovered_files(ruff_bin, repo_root, discovered)
    )
    errors = [
        *check_ruff_configs(repo_root),
        *discovery_errors,
        *_check_discovered_notebooks(discovered, repo_root),
        *check_forbidden_suppressions(files_to_scan, repo_root),
        *root_errors,
        *check_positive_controls(ruff_bin, repo_root),
    ]
    if errors:
        for line in errors:
            sys.stderr.write(f"{line}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
