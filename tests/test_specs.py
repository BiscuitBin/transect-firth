# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the Allium specifications, shared policy, `just spec-gate`, and prek hook."""

import importlib.metadata
import importlib.util
import json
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
        "tach.toml",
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
    shutil.copytree(
        REPO_ROOT / "tests" / "fixtures" / "py-lint-violation",
        tests_dir / "fixtures" / "py-lint-violation",
    )
    for test_file in ("conftest.py", "test_async.py"):
        shutil.copy2(REPO_ROOT / "tests" / test_file, tests_dir / test_file)
    return repo


# ------------------------------------------------ in-process API & controls ---


def test_repo_specs_pass_in_process_check_analyse_and_parse() -> None:
    """The root spec under `docs/specs/` passes `check`, `analyse`, and `parse` in process."""
    mod = _load_spec_gate_module()
    cfg = mod.load_config(SPEC_GATE_CONFIG)

    canonical_files = sorted(SPECS_DIR.rglob("*.allium"))
    assert canonical_files == [ROOT_SPEC], (
        f"expected one root spec {ROOT_SPEC}, got {canonical_files}"
    )

    check_report, analyse_report = _assert_specs_pass_in_process(
        [SPECS_DIR],
        fail_on=cfg.fail_on,
        fail_on_findings=cfg.fail_on_findings,
    )
    canonical_resolved = {path.resolve() for path in canonical_files}
    assert {Path(f.spec_file).resolve() for f in check_report.files} == canonical_resolved
    assert {Path(f.spec_file).resolve() for f in analyse_report.files} == canonical_resolved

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
    installed_deps = importlib.metadata.requires("transect-firth") or []
    assert not any(dep.lower().startswith("alliumpy") for dep in installed_deps)

    dev_deps: list[str] = [
        item for item in pyproject["dependency-groups"]["dev"] if isinstance(item, str)
    ]
    exact_pin = f"alliumpy=={cfg.distribution_version}"
    assert exact_pin in dev_deps, f"expected exact pin {exact_pin!r} in dev group: {dev_deps}"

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
    """Editing `fail_on` in one `spec-gate.toml` updates both CLI runs and in-process checks."""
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
        "docs/specs",
    ]
    assert mod.DEFAULT_SPECS_DIR == "docs/specs"

    # Attempting to redirect the gate away from `docs/specs` via `specs_dir` is rejected.
    redirected_cfg = _write_text(
        tmp_path / "redirect.toml",
        base_text.replace("[policy]\n", '[policy]\nspecs_dir = "scratch"\n', 1),
    )
    with pytest.raises(ValueError, match="unexpected \\[policy\\] key"):
        mod.load_config(redirected_cfg)

    info_cfg_path = _write_text(
        tmp_path / "info.toml",
        base_text.replace('fail_on = "warning"', 'fail_on = "info"', 1),
    )
    info_cfg = mod.load_config(info_cfg_path)
    info_cmd = mod.build_gate_command(
        "/bin/alliumpy",
        info_cfg,
        ["custom/spec.allium", "-dash.allium"],
        output_format="github",
    )
    assert info_cmd[2:8] == ["--fail-on", "info", "--fail-on-findings", "--format", "github", "--"]
    assert info_cmd[8:] == ["custom/spec.allium", "./-dash.allium"]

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

    # Live end-to-end execution of `run_spec_gate` honours the config's threshold.
    gate_env = _spec_gate_env(github_actions=None)
    assert (
        mod.run_spec_gate([str(info_dir)], config_path=SPEC_GATE_CONFIG, env=gate_env)
        == EXIT_PASSED
    )
    assert mod.run_spec_gate([str(info_dir)], config_path=info_cfg_path, env=gate_env) == (
        EXIT_FAILED
    )


def _just_recipe_lines(lines: list[str], header_prefix: str) -> list[str]:
    start = next(i for i, line in enumerate(lines) if line.startswith(header_prefix))
    body: list[str] = []
    for line in lines[start + 1 :]:
        if line and not line[0].isspace():
            break
        if line.strip():
            body.append(line.strip())
    return body


def test_justfile_spec_gate_is_offline_and_included_in_check() -> None:
    """`Justfile` defines offline `spec-gate *paths` and runs it in `just check`."""
    lines = (REPO_ROOT / "Justfile").read_text(encoding="utf-8").splitlines()
    recipe_lines = _just_recipe_lines(lines, "spec-gate ")

    assert len(recipe_lines) == 1, f"expected single passthrough command: {recipe_lines}"
    cmd = recipe_lines[0]
    assert "--frozen" in cmd.split()
    assert "--offline" in cmd.split()
    assert "scripts/spec_gate.py" in cmd

    check_block = "\n".join(_just_recipe_lines(lines, "check:"))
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
async def test_just_spec_gate_supports_multiple_relative_and_dash_paths(tmp_path: Path) -> None:
    """Multiple paths, subdirectory-relative paths, and dash-prefixed names work safely."""
    clean_a = _write_text(tmp_path / "a.allium", _CLEAN_SPEC)
    clean_b = _write_text(tmp_path / "b.allium", _CLEAN_SPEC)
    warn_c = _write_text(tmp_path / "c.allium", _WARNING_SPEC)

    both_clean = await _run_just_spec_gate(clean_a, clean_b)
    assert both_clean.returncode == EXIT_PASSED, both_clean.stdout + both_clean.stderr
    assert "2 files," in both_clean.stdout

    mixed = await _run_just_spec_gate(clean_a, warn_c)
    assert mixed.returncode == EXIT_FAILED, mixed.stdout + mixed.stderr
    assert "2 files," in mixed.stdout

    # Direct script execution from a subdirectory resolves relative paths and dash-prefixed names.
    sub_dir = _make_dir(tmp_path / "nested")
    _write_text(sub_dir / "local.allium", _CLEAN_SPEC)
    _write_text(sub_dir / "-dash.allium", _CLEAN_SPEC)
    rel_proc = await anyio.run_process(
        [sys.executable, str(SPEC_GATE_SCRIPT), "local.allium", "-dash.allium"],
        cwd=sub_dir,
        env=_spec_gate_env(github_actions=None),
        check=False,
    )
    rel_out = rel_proc.stdout.decode("utf-8", errors="replace")
    assert rel_proc.returncode == EXIT_PASSED, rel_out + rel_proc.stderr.decode(
        "utf-8", errors="replace"
    )
    assert "2 files," in rel_out

    # Passing `--help` as a path normalizes to `./--help` (exit 1 unreadable, never exit 3 crash).
    help_path_proc = await anyio.run_process(
        [sys.executable, str(SPEC_GATE_SCRIPT), "--", "--help"],
        cwd=sub_dir,
        env=_spec_gate_env(github_actions=None),
        check=False,
    )
    assert help_path_proc.returncode == EXIT_FAILED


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


def _hook_commit_env() -> dict[str, str]:
    """Build a PATH excluding the parent test `.venv/bin` while exposing `just`.

    Returns:
        Extra environment mapping suitable for isolated commit-hook runs.
    """
    venv_bin = Path(sys.executable).parent.resolve()
    base_entries = [
        entry
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry and Path(entry).resolve() != venv_bin
    ]
    just_dir = str(Path(_just_bin()).parent)
    return {"PATH": os.pathsep.join([just_dir, *base_entries])}


async def _init_synced_hook_repo(repo_dir: Path) -> Path:
    """Create a temporary git repo with an offline `.venv` and installed commit hooks.

    Returns:
        Initialized temporary repository root path.
    """
    repo = _prepare_hook_test_repo(repo_dir)
    await run_git(repo, "init")

    sync_proc = await anyio.run_process(
        [_uv_bin(), "sync", "--locked", "--offline", "--quiet"],
        cwd=repo,
        env=isolated_git_env(
            {"UV_PROJECT_ENVIRONMENT": str(repo / ".venv")},
            strip_virtual_env=True,
        ),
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
    return repo


@pytest.mark.anyio
async def test_prek_spec_gate_hook_fires_on_allium_and_config_commits(tmp_path: Path) -> None:
    """The local `spec-gate` hook fires on `.allium` and `spec-gate.toml` changes."""
    repo = await _init_synced_hook_repo(tmp_path / "hook-repo")
    commit_env = _hook_commit_env()

    # 1. Staging a `.allium` file with a warning triggers `spec-gate` and blocks the commit.
    extra_spec = _write_text(repo / "docs" / "specs" / "extra.allium", _WARNING_SPEC)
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

    # 2. Replacing with an info-only spec passes under `fail_on = "warning"`.
    _write_text(extra_spec, _INFO_ONLY_SPEC)
    await run_git(repo, "add", "docs/specs/extra.allium")
    passed = await run_git(
        repo,
        "commit",
        "-m",
        "add info spec",
        check_ok=True,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    assert "Allium spec gate" in (passed.stdout + passed.stderr)

    # 3. Tightening `docs/specs/spec-gate.toml` to `fail_on = "info"` triggers `spec-gate`
    # and blocks the commit against the info-only spec.
    cfg_file = repo / "docs" / "specs" / "spec-gate.toml"
    cfg_text = cfg_file.read_text(encoding="utf-8")
    _write_text(cfg_file, cfg_text.replace('fail_on = "warning"', 'fail_on = "info"', 1))
    await run_git(repo, "add", "docs/specs/spec-gate.toml")
    cfg_blocked = await run_git(
        repo,
        "commit",
        "-m",
        "tighten threshold to info",
        check_ok=False,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    cfg_output = cfg_blocked.stdout + cfg_blocked.stderr
    assert cfg_blocked.returncode != EXIT_PASSED, cfg_output
    assert "Allium spec gate" in cfg_output
    assert "Item.note" in cfg_output


def _assert_no_token_leak(
    returncode: int,
    output: str,
    fake_token: str,
    token_body: str,
    *,
    required_marker: str,
) -> None:
    assert returncode != EXIT_PASSED, output
    assert required_marker in output, output
    assert fake_token not in output
    assert token_body not in output


@pytest.mark.anyio
async def test_spec_gate_hook_prescan_blocks_draft_symlink_and_direct_prek_secrets(
    tmp_path: Path,
) -> None:
    """Hook gate catches untracked drafts, symlinks, bare `--`, and direct `prek` runs."""
    repo = await _init_synced_hook_repo(tmp_path / "secret-hook-repo")
    commit_env = _hook_commit_env()
    fake_token, token_body = _make_fake_github_token(
        ("7Q4m", "K9xW", "2pL6", "nR8v", "T5bY", "3cZ1", "dF0h", "J4sK", "8uM2"),
    )
    secret_body = f"-- allium: 3\nentity {fake_token} {{}}\n"
    extra_spec = _write_text(repo / "docs" / "specs" / "extra.allium", _CLEAN_SPEC)

    # 1. Untracked non-ignored draft `.allium` with fake token is caught with REDACTED output.
    draft_spec = _write_text(repo / "docs" / "specs" / "draft_leak.allium", secret_body)
    await run_git(repo, "add", "docs/specs/extra.allium")
    draft_res = await run_git(
        repo,
        "commit",
        "-m",
        "commit beside untracked secret spec",
        check_ok=False,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    _assert_no_token_leak(
        draft_res.returncode,
        draft_res.stdout + draft_res.stderr,
        fake_token,
        token_body,
        required_marker="REDACTED",
    )
    await anyio.Path(draft_spec).unlink()

    # 2. Symlinked `.allium` (pointing outside the repo) and a directory symlink cycle are
    # refused before Allium runs, leaking nothing and never hanging.
    external_secret = _write_text(tmp_path / "outside.allium", secret_body)
    linked_spec = repo / "docs" / "specs" / "linked.allium"
    loop_dir = repo / "docs" / "specs" / "loop"
    await anyio.Path(linked_spec).symlink_to(external_secret)
    await anyio.Path(loop_dir).symlink_to(repo / "docs" / "specs")
    sym_res = await run_git(
        repo,
        "commit",
        "-m",
        "commit beside symlinked secret spec",
        check_ok=False,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    _assert_no_token_leak(
        sym_res.returncode,
        sym_res.stdout + sym_res.stderr,
        fake_token,
        token_body,
        required_marker="refusing symlink",
    )
    await anyio.Path(linked_spec).unlink()
    await anyio.Path(loop_dir).unlink()

    # 3. Bare `--` under hook scope still triggers secret pre-scanning, and direct
    # `prek run spec-gate` (`PRE_COMMIT=1`, unset scope) pre-scans tracked `.allium` files.
    _write_text(extra_spec, secret_body)
    await run_git(repo, "add", "docs/specs/extra.allium")
    await run_git(repo, "commit", "--no-verify", "-m", "seed tracked secret for direct prek test")

    direct_env = isolated_git_env(
        {**commit_env, "PRE_COMMIT": "1", "UV_OFFLINE": "1"},
        strip_virtual_env=True,
    )
    direct_env.pop("TRANSECT_FIRTH_HOOK_SCOPE", None)
    direct_proc = await anyio.run_process(
        [str(repo / ".venv" / "bin" / "python"), str(repo / "scripts" / "spec_gate.py"), "--"],
        cwd=repo,
        env=direct_env,
        check=False,
    )
    _assert_no_token_leak(
        direct_proc.returncode,
        direct_proc.stdout.decode("utf-8", errors="replace")
        + direct_proc.stderr.decode("utf-8", errors="replace"),
        fake_token,
        token_body,
        required_marker="REDACTED",
    )


@pytest.mark.anyio
async def test_full_just_check_blocks_symlink_and_ignored_spec_secrets_without_leak(
    tmp_path: Path,
) -> None:
    """`just check` refuses symlinks and git-ignored `.allium` drafts before Allium echoes them."""
    repo = await _init_synced_hook_repo(tmp_path / "full-check-repo")
    check_env = isolated_git_env(_hook_commit_env(), strip_virtual_env=True)
    check_env.pop("UV_PROJECT_ENVIRONMENT", None)
    check_env.pop("TRANSECT_FIRTH_HOOK_SCOPE", None)
    check_env.pop("PRE_COMMIT", None)

    fake_token, token_body = _make_fake_github_token(
        ("5R9n", "W2kM", "8qT4", "vP6x", "B3yH", "1cJ7", "dL0z", "F4sN", "9eK2"),
    )
    secret_body = f"-- allium: 3\nentity {fake_token} {{}}\n"

    # 1. Synthetic token in a symlink target under `docs/specs/`.
    external_file = _write_text(tmp_path / "external_secret.allium", secret_body)
    linked_spec = repo / "docs" / "specs" / "linked_secret.allium"
    await anyio.Path(linked_spec).symlink_to(external_file)
    sym_file_proc = await anyio.run_process(
        [_just_bin(), "check"],
        cwd=repo,
        env=check_env,
        check=False,
    )
    _assert_no_token_leak(
        sym_file_proc.returncode,
        sym_file_proc.stdout.decode("utf-8", errors="replace")
        + sym_file_proc.stderr.decode("utf-8", errors="replace"),
        fake_token,
        token_body,
        required_marker="refusing symlink",
    )
    await anyio.Path(linked_spec).unlink()

    # 2. Synthetic token inside a symlinked directory under `docs/specs/`.
    external_dir = _make_dir(tmp_path / "external_dir")
    _write_text(external_dir / "nested_secret.allium", secret_body)
    linked_dir = repo / "docs" / "specs" / "linked_dir"
    await anyio.Path(linked_dir).symlink_to(external_dir)
    sym_dir_proc = await anyio.run_process(
        [_just_bin(), "check"],
        cwd=repo,
        env=check_env,
        check=False,
    )
    _assert_no_token_leak(
        sym_dir_proc.returncode,
        sym_dir_proc.stdout.decode("utf-8", errors="replace")
        + sym_dir_proc.stderr.decode("utf-8", errors="replace"),
        fake_token,
        token_body,
        required_marker="refusing symlink",
    )
    await anyio.Path(linked_dir).unlink()

    # 3. Synthetic token inside a git-ignored `.allium` draft (`.env.*` matches root `.gitignore`).
    ignored_spec = _write_text(repo / "docs" / "specs" / ".env.draft.allium", secret_body)
    ignored_proc = await anyio.run_process(
        [_just_bin(), "check"],
        cwd=repo,
        env=check_env,
        check=False,
    )
    _assert_no_token_leak(
        ignored_proc.returncode,
        ignored_proc.stdout.decode("utf-8", errors="replace")
        + ignored_proc.stderr.decode("utf-8", errors="replace"),
        fake_token,
        token_body,
        required_marker="refusing git-ignored .allium file",
    )
    await anyio.Path(ignored_spec).unlink()


@pytest.mark.anyio
async def test_prek_spec_gate_hook_catches_spec_deletions_and_renames(tmp_path: Path) -> None:
    """Real commits deleting or renaming `docs/specs/transect-firth.allium` away are blocked."""
    repo = await _init_synced_hook_repo(tmp_path / "delete-rename-repo")
    commit_env = _hook_commit_env()

    # 1. Deleting the sole root spec is caught despite prek skipping deleted paths.
    await run_git(repo, "rm", "docs/specs/transect-firth.allium")
    del_res = await run_git(
        repo,
        "commit",
        "-m",
        "delete root spec",
        check_ok=False,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    del_out = del_res.stdout + del_res.stderr
    assert del_res.returncode != EXIT_PASSED, del_out
    assert "Allium spec gate" in del_out
    assert "no .allium files remain" in del_out
    await run_git(repo, "reset", "--hard", "HEAD")

    # 2. Renaming the root spec out of `docs/specs/` to a non-`.allium` file is caught.
    await run_git(repo, "mv", "docs/specs/transect-firth.allium", "docs/renamed.txt")
    mv_txt = await run_git(
        repo,
        "commit",
        "-m",
        "rename spec to txt",
        check_ok=False,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    mv_txt_out = mv_txt.stdout + mv_txt.stderr
    assert mv_txt.returncode != EXIT_PASSED, mv_txt_out
    assert "Allium spec gate" in mv_txt_out
    assert "no .allium files remain" in mv_txt_out
    await run_git(repo, "reset", "--hard", "HEAD")

    # 3. Renaming the root spec out of `docs/specs/` to another `.allium` path is caught.
    await run_git(repo, "mv", "docs/specs/transect-firth.allium", "docs/moved.allium")
    mv_allium = await run_git(
        repo,
        "commit",
        "-m",
        "move spec outside docs/specs",
        check_ok=False,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    mv_allium_out = mv_allium.stdout + mv_allium.stderr
    assert mv_allium.returncode != EXIT_PASSED, mv_allium_out
    assert "Allium spec gate" in mv_allium_out
    assert "no .allium files remain" in mv_allium_out
    await run_git(repo, "reset", "--hard", "HEAD")

    # 4. Untracking the spec via `git rm --cached` (still present on disk) is also caught.
    await run_git(repo, "rm", "--cached", "docs/specs/transect-firth.allium")
    rm_cached = await run_git(
        repo,
        "commit",
        "-m",
        "untrack root spec",
        check_ok=False,
        extra_env=commit_env,
        strip_virtual_env=True,
    )
    rm_cached_out = rm_cached.stdout + rm_cached.stderr
    assert rm_cached.returncode != EXIT_PASSED, rm_cached_out
    assert "Allium spec gate" in rm_cached_out
    assert "no .allium files remain" in rm_cached_out
    await run_git(repo, "reset", "--hard", "HEAD")

    # 5. Unrelated commit (touching neither `.allium` nor `docs/specs/`) still passes cleanly.
    _write_text(repo / "README.md", "# transect-firth\n\nUpdated readme.\n")
    await run_git(repo, "add", "README.md")
    await run_git(
        repo,
        "commit",
        "-m",
        "unrelated readme update",
        check_ok=True,
        extra_env=commit_env,
        strip_virtual_env=True,
    )


def _cli_entry_points() -> tuple[tuple[str, list[str]], ...]:
    script = shutil.which("transect-firth", path=str(Path(sys.executable).parent))
    assert script is not None, f"no transect-firth console script beside {sys.executable}"
    return (
        ("console_script", [script]),
        ("module_entry", [sys.executable, "-I", "-m", "transect_firth"]),
    )


@pytest.mark.anyio
async def test_root_spec_matches_observed_cli_behaviour_on_both_entry_points() -> None:
    """Both `transect-firth` and `python -m transect_firth` satisfy every root-spec contract."""
    version = importlib.metadata.version("transect-firth")
    expected_version_line = f"transect-firth {version}\n"

    outputs_by_entry: dict[str, dict[str, tuple[int, str, str]]] = {}
    for name, base_cmd in _cli_entry_points():
        recorded: dict[str, tuple[int, str, str]] = {}
        for case, argv in (
            ("version", ["--version"]),
            ("help_long", ["--help"]),
            ("help_short", ["-h"]),
            ("no_args", []),
            ("unknown_flag", ["--no-such-option"]),
            ("unknown_positional", ["unexpected-arg"]),
        ):
            proc = await anyio.run_process([*base_cmd, *argv], check=False)
            recorded[case] = (
                proc.returncode,
                proc.stdout.decode("utf-8"),
                proc.stderr.decode("utf-8"),
            )
        outputs_by_entry[name] = recorded

        # VersionContract: exact version line with trailing newline, empty stderr, exit 0.
        v_rc, v_out, v_err = recorded["version"]
        assert v_rc == EXIT_PASSED
        assert v_out == expected_version_line
        assert not v_err

        # HelpContract: --help, -h, and no arguments print the same usage block listing options.
        for help_case in ("help_long", "help_short", "no_args"):
            h_rc, h_out, h_err = recorded[help_case]
            assert h_rc == EXIT_PASSED
            assert h_out.startswith("usage: transect-firth")
            assert "-h" in h_out
            assert "--help" in h_out
            assert "--version" in h_out
            assert h_out.endswith("\n")
            assert not h_err
        assert recorded["help_long"] == recorded["help_short"] == recorded["no_args"]

        # UsageErrorContract: empty stdout, usage line + error naming offending argument, exit 2.
        for err_case, offending in (
            ("unknown_flag", "--no-such-option"),
            ("unknown_positional", "unexpected-arg"),
        ):
            e_rc, e_out, e_err = recorded[err_case]
            assert e_rc == EXIT_USAGE
            assert not e_out
            assert e_err.startswith("usage: transect-firth")
            assert "unrecognized arguments" in e_err
            assert offending in e_err

    # EquivalentEntryPoints: console script and `python -m transect_firth` are byte-identical.
    assert outputs_by_entry["console_script"] == outputs_by_entry["module_entry"]


def _run_recursive_regex(match_strings: list[str], content: str) -> list[re.Match[str]]:
    slices = [content]
    final_matches: list[re.Match[str]] = []
    for idx, raw_pattern in enumerate(match_strings):
        compiled = re.compile(re.sub(r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P<\1>", raw_pattern))
        next_slices: list[str] = []
        for text_slice in slices:
            found = list(compiled.finditer(text_slice))
            if idx == len(match_strings) - 1:
                final_matches.extend(found)
            else:
                next_slices.extend(match.group(0) for match in found)
        slices = next_slices
    return final_matches


def _assert_alliumpy_renovate_manager(
    managers: list[dict[str, object]],
    dep_type: str,
    expected_val: str,
    spec_gate_text: str,
) -> dict[str, object]:
    mgr = next(m for m in managers if m.get("depTypeTemplate") == dep_type)
    assert mgr.get("depNameTemplate") == "alliumpy"
    assert mgr.get("datasourceTemplate") == "pypi"
    assert mgr.get("versioningTemplate") == "pep440"
    assert mgr.get("managerFilePatterns") == ["/^docs/specs/spec-gate\\.toml$/"]

    raw_match_strings = mgr["matchStrings"]
    assert isinstance(raw_match_strings, list)
    match_strings = [str(item) for item in raw_match_strings]
    matches = _run_recursive_regex(match_strings, spec_gate_text)
    assert len(matches) == 1
    assert matches[0].groupdict()["currentValue"] == expected_val
    template = str(mgr["autoReplaceStringTemplate"])
    rendered = template.replace(
        "{{{indentation}}}",
        matches[0].groupdict().get("indentation", ""),
    ).replace("{{{newValue}}}", expected_val)
    assert rendered == matches[0].group(0)

    # Decoy table and commented lines must never match.
    decoy = (
        '[other]\ndistribution_version = "9.9.9"\nallium_version = "9.9.9"\n\n'
        "[alliumpy]\n"
        '# distribution_version = "0.0.1"\n'
        '# allium_version = "0.0.1"\n'
    )
    assert _run_recursive_regex(match_strings, decoy) == []
    return mgr


def test_renovate_groups_alliumpy_pin_and_spec_gate_version_record() -> None:
    """`renovate.json` groups `alliumpy` across `pyproject.toml` and `spec-gate.toml`."""
    renovate_path = REPO_ROOT / "renovate.json"
    assert renovate_path.is_file()
    data = json.loads(renovate_path.read_text(encoding="utf-8"))

    rules: list[dict[str, object]] = data["packageRules"]
    assert any(
        rule.get("matchPackageNames") == ["alliumpy"] and rule.get("groupName") == "alliumpy"
        for rule in rules
    )

    mod = _load_spec_gate_module()
    cfg = mod.load_config(SPEC_GATE_CONFIG)
    spec_gate_text = SPEC_GATE_CONFIG.read_text(encoding="utf-8")
    managers: list[dict[str, object]] = data["customManagers"]

    _assert_alliumpy_renovate_manager(
        managers,
        "alliumpy-distribution-version",
        cfg.distribution_version,
        spec_gate_text,
    )
    upstream_mgr = _assert_alliumpy_renovate_manager(
        managers,
        "alliumpy-upstream-version",
        cfg.allium_version,
        spec_gate_text,
    )
    extract_re = re.compile(
        re.sub(
            r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>",
            r"(?P<\1>",
            str(upstream_mgr["extractVersionTemplate"]),
        ),
    )
    for raw_ver, expected_upstream in (
        ("3.6.1.post1", "3.6.1"),
        ("3.7.2.post2", "3.7.2"),
        ("3.7.2", "3.7.2"),
    ):
        matched = extract_re.search(raw_ver)
        assert matched is not None
        assert matched.group("version") == expected_upstream
    assert extract_re.search("3.8.0rc1") is None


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
