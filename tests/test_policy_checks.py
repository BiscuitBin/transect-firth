# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Tests for banned-api configs, lockfile deny-list, suppression bans, and positive controls."""

import importlib.util
import json
import re
import shutil
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest

if TYPE_CHECKING:
    from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "py-lint-violation"

EXPECTED_ROOT_BANNED_API: dict[str, str] = {
    "asyncio": "Use anyio; every task lives in an anyio task group.",
    "trio": "Use anyio; tests pick a backend through the anyio pytest plugin.",
    "threading": "Use anyio.to_thread, anyio.from_thread or a blocking portal.",
    "_thread": "Use anyio.to_thread, anyio.from_thread or a blocking portal.",
    "concurrent.futures": "Use anyio.to_thread or anyio.to_process.",
    "concurrent.interpreters": "Use anyio.to_thread or anyio.to_process.",
    "multiprocessing": "Use anyio.to_process or anyio.open_process.",
    "subprocess": "Use anyio.run_process or anyio.open_process; only scripts/ may import it.",
    "os.fork": "Use anyio.open_process.",
    "os.forkpty": "Use anyio.open_process.",
    "os.system": "Use anyio.run_process.",
    "os.popen": "Use anyio.run_process or anyio.open_process.",
    "os.spawnl": "Use anyio.open_process.",
    "os.spawnle": "Use anyio.open_process.",
    "os.spawnlp": "Use anyio.open_process.",
    "os.spawnlpe": "Use anyio.open_process.",
    "os.spawnv": "Use anyio.open_process.",
    "os.spawnve": "Use anyio.open_process.",
    "os.spawnvp": "Use anyio.open_process.",
    "os.spawnvpe": "Use anyio.open_process.",
    "os.posix_spawn": "Use anyio.open_process.",
    "os.posix_spawnp": "Use anyio.open_process.",
    "pty.fork": "Use anyio.open_process.",
    "pty.spawn": "Use anyio.run_process or anyio.open_process.",
    "unittest": "Use pytest; unittest is not used in this project.",
    "unittest.mock": "Do not mock; fake at the boundary: httpx2 transports, or a small fake.",
    "mock": "Do not mock; fake at the boundary: httpx2 transports, or a small fake.",
    "pytest_mock": "Do not mock; fake at the boundary: httpx2 transports, or a small fake.",
    "asynctest": "Use pytest with the anyio plugin; asynctest is built on unittest.",
    "httpx": "Use httpx2; httpx is unmaintained.",
    "respx": "Fake HTTP with httpx2's own transports; respx only patches httpx.",
}

_DEP_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _load_script(name: str) -> ModuleType:
    """Load a standalone check script by path for direct unit testing.

    Returns:
        Imported module object for `scripts/<name>`.
    """
    path = SCRIPTS_DIR / name
    assert path.is_file(), f"missing script: {path}"
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tool_bin(name: str) -> str:
    """Resolve a tool executable living beside the active Python interpreter.

    Returns:
        Absolute path to the requested tool executable.
    """
    resolved = shutil.which(name, path=str(Path(sys.executable).parent))
    assert resolved is not None, f"{name} executable not found beside {sys.executable}"
    return resolved


def _make_mini_repo(root: Path) -> None:
    """Populate a minimal repository layout copying real configs and positive-control fixtures."""
    (root / "src" / "transect_firth").mkdir(parents=True)
    (root / "scripts").mkdir(parents=True)
    (root / "tests" / "fixtures" / "py-lint-violation").mkdir(parents=True)

    for cfg in ("ruff.toml", "scripts/ruff.toml", "mypy.ini"):
        shutil.copy2(REPO_ROOT / cfg, root / cfg)

    valid_header = (
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Minimal module."""\n'
    )
    (root / "src" / "transect_firth" / "__init__.py").write_text(valid_header, encoding="utf-8")
    (root / "src" / "transect_firth" / "cli.py").write_text(valid_header, encoding="utf-8")
    (root / "tests" / "test_async.py").write_text(valid_header, encoding="utf-8")
    (root / "scripts" / "check.py").write_text(valid_header, encoding="utf-8")
    (root / "scripts" / "other.py").write_text(valid_header, encoding="utf-8")

    for fixture in FIXTURES_DIR.iterdir():
        if fixture.is_file():
            shutil.copy2(
                fixture,
                root / "tests" / "fixtures" / "py-lint-violation" / fixture.name,
            )


def _read_banned_api(path: Path) -> dict[str, str]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    raw = data["lint"]["flake8-tidy-imports"]["banned-api"]
    return {str(key): str(val["msg"]) for key, val in raw.items()}


# --------------------------------------------------------- ruff config bans ---


def test_root_ruff_toml_contains_exact_approved_banned_apis() -> None:
    """Root `ruff.toml` lists every approved banned API with its exact message."""
    assert _read_banned_api(REPO_ROOT / "ruff.toml") == EXPECTED_ROOT_BANNED_API


def test_scripts_ruff_toml_equals_root_minus_subprocess() -> None:
    """`scripts/ruff.toml` extends root and repeats `banned-api` minus `subprocess` alone."""
    scripts_cfg = tomllib.loads((REPO_ROOT / "scripts" / "ruff.toml").read_text(encoding="utf-8"))
    assert scripts_cfg.get("extend") == "../ruff.toml"

    root_table = _read_banned_api(REPO_ROOT / "ruff.toml")
    scripts_table = _read_banned_api(REPO_ROOT / "scripts" / "ruff.toml")

    expected_scripts = {k: v for k, v in root_table.items() if k != "subprocess"}
    assert "subprocess" in root_table
    assert "subprocess" not in scripts_table
    assert scripts_table == expected_scripts


def test_only_root_and_scripts_ruff_configs_exist(tmp_path: Path) -> None:
    """Only `ruff.toml` and `scripts/ruff.toml` exist, with no `[tool.ruff]` table."""
    mod = _load_script("check_py_lint.py")
    assert mod.check_ruff_configs(REPO_ROOT) == []

    # Negative control 1: stray nested ruff.toml under src/
    repo1 = tmp_path / "stray_ruff"
    _make_mini_repo(repo1)
    (repo1 / "src" / "ruff.toml").write_text('extend = "../ruff.toml"\n', encoding="utf-8")
    errors1 = mod.check_ruff_configs(repo1)
    assert any("src/ruff.toml" in err for err in errors1), errors1

    # Negative control 2: stray hidden .ruff.toml under tests/
    repo2 = tmp_path / "stray_dot_ruff"
    _make_mini_repo(repo2)
    (repo2 / "tests" / ".ruff.toml").write_text('extend = "../ruff.toml"\n', encoding="utf-8")
    errors2 = mod.check_ruff_configs(repo2)
    assert any("tests/.ruff.toml" in err for err in errors2), errors2

    # Negative control 3: [tool.ruff] in pyproject.toml
    repo3 = tmp_path / "tool_ruff"
    _make_mini_repo(repo3)
    (repo3 / "pyproject.toml").write_text("[tool.ruff]\nline-length = 99\n", encoding="utf-8")
    errors3 = mod.check_ruff_configs(repo3)
    assert any("[tool.ruff]" in err for err in errors3), errors3

    # Negative control 4: symlinked ruff.toml under src/
    repo4 = tmp_path / "symlink_ruff"
    _make_mini_repo(repo4)
    (repo4 / "src" / "ruff.toml").symlink_to("../ruff.toml")
    errors4 = mod.check_ruff_configs(repo4)
    assert any("src/ruff.toml" in err for err in errors4), errors4

    # Negative control 5: nested ruff.toml hidden behind a symlinked directory
    repo5 = tmp_path / "symlink_dir_ruff"
    _make_mini_repo(repo5)
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "ruff.toml").write_text('extend = "../ruff.toml"\n', encoding="utf-8")
    (repo5 / "src" / "linked").symlink_to(outside)
    errors5 = mod.check_ruff_configs(repo5)
    assert any("src/linked/ruff.toml" in err for err in errors5), errors5


@pytest.mark.parametrize(
    ("prepend", "override_snippet"),
    [
        (False, '\n[lint]\nselect = ["TID251"]\n'),
        (False, "\n[lint]\npreview = false\n"),
        (False, "\n[lint]\nexplicit-preview-rules = true\n"),
        (True, "explicit-preview-rules = true\n"),
        (False, '\n[lint]\nexclude = ["scripts/**"]\n'),
        (False, '\n[lint]\nextend-exclude = ["scripts/**"]\n'),
        (False, '\n[lint.flake8-copyright]\nnotice-rgx = ".*"\n'),
    ],
)
def test_scripts_ruff_toml_cannot_weaken_selection_preview_or_copyright(
    tmp_path: Path,
    override_snippet: str,
    *,
    prepend: bool,
) -> None:
    """`scripts/ruff.toml` cannot override selection, preview, exclude, or copyright settings."""
    mod = _load_script("check_py_lint.py")
    _make_mini_repo(tmp_path)
    scripts_cfg = tmp_path / "scripts" / "ruff.toml"
    original = scripts_cfg.read_text(encoding="utf-8")
    updated = override_snippet + original if prepend else original + override_snippet
    scripts_cfg.write_text(updated, encoding="utf-8")
    errors = mod.check_ruff_configs(tmp_path)
    assert errors, f"expected config violation for override:\n{override_snippet}"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("target_header", "setting_line"),
    [
        ("[lint]\n", "explicit-preview-rules = true\n"),
        ("", "explicit-preview-rules = true\n"),
    ],
)
async def test_root_ruff_toml_rejects_explicit_preview_rules(
    tmp_path: Path,
    target_header: str,
    setting_line: str,
) -> None:
    """`explicit-preview-rules = true` drops preview rules and is rejected in `ruff.toml`."""
    mod = _load_script("check_py_lint.py")
    _make_mini_repo(tmp_path)

    root_cfg = tmp_path / "ruff.toml"
    original = root_cfg.read_text(encoding="utf-8")
    updated = (
        original.replace(target_header, f"{target_header}{setting_line}", 1)
        if target_header
        else f"{setting_line}{original}"
    )
    root_cfg.write_text(updated, encoding="utf-8")

    errors = mod.check_ruff_configs(tmp_path)
    assert any("explicit-preview-rules" in err for err in errors), errors

    if target_header:
        proc = await anyio.run_process(
            [_tool_bin("ruff"), "check", "--show-settings", "src/transect_firth/__init__.py"],
            cwd=tmp_path,
            check=False,
        )
        assert proc.returncode == 0
        settings = proc.stdout.decode("utf-8", errors="replace")
        assert "linter.explicit_preview_rules = true" in settings
        assert "(ASYNC119)" not in settings
        assert "(PT029)" not in settings


@pytest.mark.parametrize(
    "lint_exclude_line",
    [
        'exclude = ["src/**", "scripts/**"]',
        'extend-exclude = ["src/**"]',
        'exclude = ["tests/**"]',
    ],
)
def test_root_ruff_toml_rejects_lint_level_excludes_and_directory_control_catches_them(
    tmp_path: Path,
    lint_exclude_line: str,
) -> None:
    """`[lint].exclude`/`extend-exclude` fails both config invariants and directory-based lint."""
    mod = _load_script("check_py_lint.py")
    _make_mini_repo(tmp_path)
    ruff_bin = _tool_bin("ruff")

    assert mod.check_directory_lint_catches_each_root(ruff_bin, tmp_path) == []

    root_cfg = tmp_path / "ruff.toml"
    text = root_cfg.read_text(encoding="utf-8")
    root_cfg.write_text(
        text.replace("[lint]\n", f"[lint]\n{lint_exclude_line}\n", 1),
        encoding="utf-8",
    )

    cfg_errors = mod.check_ruff_configs(tmp_path)
    assert any("[lint]." in err for err in cfg_errors), cfg_errors

    dir_errors = mod.check_directory_lint_catches_each_root(ruff_bin, tmp_path)
    assert dir_errors, f"expected directory lint control to catch {lint_exclude_line}"


def test_justfile_lock_check_passes_offline_to_every_uv_command() -> None:
    """Standalone `just lock-check` stays strictly offline without relying on `just check`."""
    min_uv_commands = 2
    lines = (REPO_ROOT / "Justfile").read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("lock-check:"))
    recipe_lines: list[str] = []
    for line in lines[start + 1 :]:
        if line and not line[0].isspace():
            break
        if line.strip():
            recipe_lines.append(line.strip())

    uv_lines = [line for line in recipe_lines if line.startswith("uv ")]
    assert len(uv_lines) >= min_uv_commands
    assert all("--offline" in line.split() for line in uv_lines), uv_lines


async def _collect_pt_async_rules(
    ruff_bin: str,
    mod: ModuleType,
) -> tuple[set[str], set[str], set[str]]:
    proc = await anyio.run_process(
        [ruff_bin, "rule", "--all", "--output-format", "json"],
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    all_rules = json.loads(proc.stdout.decode("utf-8"))

    protected_tokens: set[str] = {"pt", "async", "all"}
    active_codes: set[str] = set()
    preview_codes: set[str] = set()
    for rule in all_rules:
        code = str(rule.get("code") or "")
        name = str(rule.get("name") or "")
        category = str(rule.get("category") or "").lower()
        status = rule.get("status")
        is_active = isinstance(status, dict) and bool(status.keys() & {"Stable", "Preview"})
        if code in {"TID251", "CPY001"} and category:
            assert mod.is_protected_selector(category), (
                f"protected category {category!r} for {code} missing from PROTECTED_SELECTORS"
            )
        if code.startswith(("PT", "ASYNC")):
            protected_tokens.update({code.lower(), name.lower()})
            if category:
                protected_tokens.add(category)
            if is_active:
                active_codes.add(code)
            if rule.get("preview"):
                preview_codes.add(code)
    return protected_tokens, active_codes, preview_codes


async def _assert_effective_pt_async_rules(
    ruff_bin: str,
    target_rel: str,
    expected_codes: set[str],
) -> None:
    proc = await anyio.run_process(
        [ruff_bin, "check", "--show-settings", target_rel],
        cwd=REPO_ROOT,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    settings = proc.stdout.decode("utf-8", errors="replace")
    assert "linter.preview = enabled" in settings, target_rel
    assert "linter.explicit_preview_rules = false" in settings, target_rel
    enabled_block = settings.split("linter.rules.enabled = [", 1)[1].split("]", 1)[0]
    enabled_codes = set(re.findall(r"\(([A-Z]+[0-9]+)\)", enabled_block))
    missing = sorted(expected_codes - enabled_codes)
    assert missing == [], f"{target_rel} missing effective PT/ASYNC rules: {missing}"


@pytest.mark.anyio
async def test_pt_and_async_rule_families_stay_enabled_through_all() -> None:
    """Ruff's `PT` and `ASYNC` rules (stable and preview) stay effectively enabled via `ALL`."""
    ruff_bin = _tool_bin("ruff")
    mod = _load_script("check_py_lint.py")
    protected_tokens, active_codes, preview_codes = await _collect_pt_async_rules(ruff_bin, mod)
    assert {"ASYNC119", "PT029"}.issubset(preview_codes)

    root_data = tomllib.loads((REPO_ROOT / "ruff.toml").read_text(encoding="utf-8"))
    assert root_data["lint"]["select"] == ["ALL"]

    for cfg_rel in ("ruff.toml", "scripts/ruff.toml"):
        data = tomllib.loads((REPO_ROOT / cfg_rel).read_text(encoding="utf-8"))
        for location, selector in mod.iter_config_selectors(data):
            norm = selector.strip().lower()
            assert norm not in protected_tokens, (
                f"{cfg_rel} ignores PT/ASYNC selector {selector!r} in {location}"
            )
            assert not norm.startswith(("pt", "async")), (
                f"{cfg_rel} ignores PT/ASYNC prefix {selector!r} in {location}"
            )

    for target_rel in ("src/transect_firth/__init__.py", "scripts/check.py"):
        await _assert_effective_pt_async_rules(ruff_bin, target_rel, active_codes)


# ----------------------------------------------------------------- lockfile ---


@pytest.mark.anyio
async def test_pyproject_and_real_uv_lock_pass_deny_list() -> None:
    """Neither `pyproject.toml` nor `uv.lock` lists any mock or denied distribution."""
    mod = _load_script("check_lockfile.py")

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared: list[str] = list(pyproject.get("project", {}).get("dependencies", []))
    for extras in pyproject.get("project", {}).get("optional-dependencies", {}).values():
        declared.extend(extras)
    for group in pyproject.get("dependency-groups", {}).values():
        declared.extend(item for item in group if isinstance(item, str))

    for spec in declared:
        match = _DEP_NAME_RE.match(spec)
        assert match is not None, f"unparseable dependency spec: {spec!r}"
        normalized = mod.normalize_name(match.group(1))
        assert normalized not in mod.DENIED_PACKAGES, f"denied dependency declared: {spec!r}"
        assert "mock" not in normalized, f"mock library declared in pyproject.toml: {spec!r}"

    assert mod.find_denied_packages(REPO_ROOT / "uv.lock") == []

    proc = await anyio.run_process(
        [sys.executable, str(SCRIPTS_DIR / "check_lockfile.py")],
        cwd=REPO_ROOT,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("raw_name", "expected_canonical"),
    [
        ("mock", "mock"),
        ("Mock", "mock"),
        ("pytest-mock", "pytest-mock"),
        ("Pytest_Mock", "pytest-mock"),
        ("pytest.mock", "pytest-mock"),
        ("asynctest", "asynctest"),
        ("AsyncTest", "asynctest"),
        ("httpx", "httpx"),
        ("HTTPX", "httpx"),
        ("respx", "respx"),
        ("Respx", "respx"),
        ("biscuit-games-tooling", "biscuit-games-tooling"),
        ("Biscuit_Games.Tooling", "biscuit-games-tooling"),
    ],
)
async def test_lockfile_deny_list_rejects_denied_and_normalized_names(
    tmp_path: Path,
    raw_name: str,
    expected_canonical: str,
) -> None:
    """Synthetic lockfiles with any denied package (direct or transitive) fail."""
    mod = _load_script("check_lockfile.py")
    lockfile = tmp_path / "uv.lock"
    lockfile.write_text(
        "version = 1\n\n"
        "[[package]]\n"
        'name = "anyio"\n'
        'version = "4.16.0"\n'
        f'dependencies = [{{ name = "{raw_name}" }}]\n\n'
        "[[package]]\n"
        f'name = "{raw_name}"\n'
        'version = "1.0.0"\n',
        encoding="utf-8",
    )

    findings = mod.find_denied_packages(lockfile)
    assert len(findings) == 1
    assert findings[0][0] == raw_name
    assert mod.normalize_name(findings[0][0]) == expected_canonical

    proc = await anyio.run_process(
        [sys.executable, str(SCRIPTS_DIR / "check_lockfile.py"), "--lockfile", str(lockfile)],
        cwd=REPO_ROOT,
        check=False,
    )
    assert proc.returncode == 1
    assert expected_canonical in proc.stderr.decode("utf-8", errors="replace")


def test_lockfile_deny_list_allows_httpx2(tmp_path: Path) -> None:
    """Safe successor `httpx2` is not confused with `httpx`."""
    mod = _load_script("check_lockfile.py")
    lockfile = tmp_path / "uv.lock"
    lockfile.write_text(
        'version = 1\n\n[[package]]\nname = "httpx2"\nversion = "2.18.1"\n',
        encoding="utf-8",
    )
    assert mod.find_denied_packages(lockfile) == []


# --------------------------------------------------------- suppression bans ---


@pytest.mark.parametrize(
    "comment",
    [
        "# noqa",
        "# noqa - blanket",
        "# noqa: TID251",
        "# noqa: tid251",
        "# noqa: TID",
        "# noqa: TID2",
        "# noqa: TID25",
        "# noqa: banned-api",
        "# noqa: F401, TID251",
        "# noqa: F401 tid251",
        "# noqa: CPY001",
        "# noqa: CPY",
        "# noqa: CPY0",
        "# noqa: missing-copyright-notice",
        "# noqa: ALL",
        "# flake8: noqa",
        "# flake8: noqa: TID251",
        "# flake8: noqa: CPY001",
        "# ruff: noqa",
        "# ruff: noqa: TID251",
        "# ruff: noqa: TID2",
        "# ruff: noqa: CPY001",
        "# ruff: noqa: CPY",
        "# ruff: ignore[banned-api]",
        "# ruff: ignore[TID251]",
        "# ruff: ignore[TID]",
        "# ruff: ignore[TID2]",
        "# ruff: ignore[missing-copyright-notice]",
        "# ruff: ignore[CPY001]",
        "# ruff: ignore[CPY]",
        "# ruff: ignore[ALL]",
        "# ruff: ignore[unused-import, banned-api]",
        "# ruff: file-ignore[banned-api]",
        "# ruff: file-ignore[TID251]",
        "# ruff: file-ignore[TID2]",
        "# ruff: file-ignore[missing-copyright-notice]",
        "# ruff: file-ignore[CPY001]",
        "# ruff: file-ignore[CPY]",
        "# ruff: disable[banned-api]",
        "# ruff: disable[TID251]",
        "# ruff: disable[TID]",
        "# ruff: disable[missing-copyright-notice]",
        "# ruff: disable[CPY001]",
        "# ruff: disable[CPY]",
        "# fmt: skip  # ruff: ignore[banned-api]",
        "# harmless note  # noqa: TID251",
        "# harmless note  # ruff: file-ignore[CPY001]",
        "# harmless note  # noqa",
    ],
)
def test_suppression_check_rejects_every_forbidden_comment_form(
    tmp_path: Path,
    comment: str,
) -> None:
    """Every inline suppression naming TID251/CPY001 by code, name, or prefix is caught."""
    mod = _load_script("check_py_lint.py")
    sample = tmp_path / "sample.py"
    sample.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Sample."""\n'
        f"import os  {comment}\n",
        encoding="utf-8",
    )
    violations = mod.check_forbidden_suppressions([sample], tmp_path)
    assert violations, f"did not catch forbidden suppression: {comment!r}"
    assert "sample.py" in violations[0]


@pytest.mark.parametrize("cfg_rel", ["ruff.toml", "scripts/ruff.toml"])
@pytest.mark.parametrize(
    "selector",
    [
        "banned-api",
        "TID251",
        "TID2",
        "TID",
        "restriction",
        "missing-copyright-notice",
        "CPY001",
        "CPY",
        "pedantic",
        "ALL",
    ],
)
def test_suppression_check_rejects_per_file_ignores_in_both_configs(
    tmp_path: Path,
    cfg_rel: str,
    selector: str,
) -> None:
    """Config `per-file-ignores` naming TID251/CPY001 by code, name, or prefix fail."""
    mod = _load_script("check_py_lint.py")
    _make_mini_repo(tmp_path)
    cfg = tmp_path / cfg_rel
    text = cfg.read_text(encoding="utf-8")
    if "[lint.per-file-ignores]" in text:
        updated = text.replace(
            "[lint.per-file-ignores]",
            f'[lint.per-file-ignores]\n"src/**" = ["{selector}"]',
        )
    else:
        updated = f'{text}\n[lint.per-file-ignores]\n"scripts/**" = ["{selector}"]\n'
    cfg.write_text(updated, encoding="utf-8")

    errors = mod.check_ruff_configs(tmp_path)
    assert any(cfg_rel in err and selector in err for err in errors), errors


def test_suppression_check_allows_other_rules_and_strings(tmp_path: Path) -> None:
    """Unrelated `ruff: ignore[...]` with reason and string literals mentioning directives pass."""
    mod = _load_script("check_py_lint.py")
    sample = tmp_path / "clean.py"
    sample.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Sample mentioning # ruff: ignore[banned-api] and # noqa: CPY001 in docstring."""\n'
        'TEXT = "# ruff: disable[TID251]"\n'
        "# Prose mentioning noqa and banned-api is fine.\n"
        "assert True  # ruff: ignore[assert]  reason mentioning banned-api and CPY001\n",
        encoding="utf-8",
    )
    assert mod.check_forbidden_suppressions([sample], tmp_path) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        (
            "src/transect_firth/mod_ignore.py",
            (
                "# Copyright 2026 Steven Cutting\n"
                "# SPDX-License-Identifier: Apache-2.0\n"
                '"""Bypass attempt via ruff: ignore[banned-api]."""\n\n'
                "import asyncio  # ruff: ignore[banned-api]  sneaky\n\n"
                "USED: object = asyncio\n"
            ),
        ),
        (
            "src/transect_firth/mod_file_ignore.py",
            (
                "# ruff: file-ignore[missing-copyright-notice]\n"
                '"""Bypass attempt via ruff: file-ignore[missing-copyright-notice]."""\n'
            ),
        ),
        (
            "src/transect_firth/mod_disable.py",
            (
                "# Copyright 2026 Steven Cutting\n"
                "# SPDX-License-Identifier: Apache-2.0\n"
                '"""Bypass attempt via ruff: disable[banned-api]."""\n\n'
                "# ruff: disable[banned-api]\n"
                "import asyncio\n\n"
                "# ruff: enable[banned-api]\n\n"
                "USED: object = asyncio\n"
            ),
        ),
        (
            "src/transect_firth/stub.pyi",
            (
                "# Copyright 2026 Steven Cutting\n"
                "# SPDX-License-Identifier: Apache-2.0\n"
                "import asyncio  # ruff: ignore[banned-api]  stub bypass\n\n"
                "USED: asyncio.Future[int]\n"
            ),
        ),
    ],
)
async def test_suppression_guard_catches_directives_that_ruff_itself_honours(
    tmp_path: Path,
    rel_path: str,
    content: str,
) -> None:
    """Suppressed files passing `ruff check .` are still rejected by `check_py_lint.py`."""
    _make_mini_repo(tmp_path)
    target = tmp_path / rel_path
    target.write_text(content, encoding="utf-8")

    ruff_proc = await anyio.run_process(
        [_tool_bin("ruff"), "check", "--no-cache", "."],
        cwd=tmp_path,
        check=False,
    )
    assert ruff_proc.returncode == 0, ruff_proc.stdout.decode(
        "utf-8", errors="replace"
    ) + ruff_proc.stderr.decode("utf-8", errors="replace")

    lint_proc = await anyio.run_process(
        [sys.executable, str(SCRIPTS_DIR / "check_py_lint.py"), "--repo-root", str(tmp_path)],
        cwd=tmp_path,
        check=False,
    )
    assert lint_proc.returncode == 1
    assert rel_path in lint_proc.stderr.decode("utf-8", errors="replace")


@pytest.mark.anyio
async def test_py_lint_rejects_ipynb_notebooks_even_when_ruff_passes(tmp_path: Path) -> None:
    """A `.ipynb` with `# ruff: ignore[banned-api]` cannot slip past `check_py_lint.py`."""
    _make_mini_repo(tmp_path)
    notebook_rel = "src/transect_firth/sneaky.ipynb"
    notebook = {
        "cells": [
            {
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": [
                    "# Copyright 2026 Steven Cutting\n",
                    "# SPDX-License-Identifier: Apache-2.0\n",
                    '"""Notebook bypass probe."""\n',
                    "\n",
                    "import asyncio  # ruff: ignore[banned-api]  sneaky\n",
                    "\n",
                    "USED: object = asyncio\n",
                ],
            }
        ],
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    (tmp_path / notebook_rel).write_text(json.dumps(notebook, indent=1), encoding="utf-8")

    ruff_proc = await anyio.run_process(
        [_tool_bin("ruff"), "check", "--no-cache", "."],
        cwd=tmp_path,
        check=False,
    )
    assert ruff_proc.returncode == 0, ruff_proc.stdout.decode(
        "utf-8", errors="replace"
    ) + ruff_proc.stderr.decode("utf-8", errors="replace")

    lint_proc = await anyio.run_process(
        [sys.executable, str(SCRIPTS_DIR / "check_py_lint.py"), "--repo-root", str(tmp_path)],
        cwd=tmp_path,
        check=False,
    )
    assert lint_proc.returncode == 1
    assert notebook_rel in lint_proc.stderr.decode("utf-8", errors="replace")


# -------------------------------------------------------- positive controls ---


@pytest.mark.anyio
async def test_py_lint_controls_pass_on_real_repo() -> None:
    """Real repo passes all py-lint config, suppression, root, and positive-control checks."""
    proc = await anyio.run_process(
        [sys.executable, str(SCRIPTS_DIR / "check_py_lint.py")],
        cwd=REPO_ROOT,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")


def test_py_lint_controls_fail_when_ruff_or_banned_fixtures_are_fixed(tmp_path: Path) -> None:
    """Fixing any rule in `ruff.py` or any banned-api fixture causes positive controls to fail."""
    mod = _load_script("check_py_lint.py")
    _make_mini_repo(tmp_path)
    ruff_bin = _tool_bin("ruff")
    fixtures_dir = tmp_path / "tests" / "fixtures" / "py-lint-violation"
    ruff_fixture = fixtures_dir / "ruff.py"
    original = ruff_fixture.read_text(encoding="utf-8")

    assert mod.check_positive_controls(ruff_bin, tmp_path) == []

    # Removing F401 fails.
    ruff_fixture.write_text(original.replace("import os\n", ""), encoding="utf-8")
    assert any("F401" in err for err in mod.check_positive_controls(ruff_bin, tmp_path))

    # Shortening E501 fails.
    ruff_fixture.write_text(
        "\n".join(
            'LONG_LINE = "short"' if line.startswith("LONG_LINE =") else line
            for line in original.splitlines()
        )
        + "\n",
        encoding="utf-8",
    )
    assert any("E501" in err for err in mod.check_positive_controls(ruff_bin, tmp_path))

    # Fixing PT009 fails.
    ruff_fixture.write_text(
        original.replace("self.assertEqual(1, 1)", "assert 1 == 1"),
        encoding="utf-8",
    )
    assert any("PT009" in err for err in mod.check_positive_controls(ruff_bin, tmp_path))
    ruff_fixture.write_text(original, encoding="utf-8")

    # Fixing any banned-api fixture fails its control.
    clean_module = (
        '# Copyright 2026 Steven Cutting\n# SPDX-License-Identifier: Apache-2.0\n"""Fixed."""\n'
    )
    for filename, api in mod.BANNED_API_FIXTURES:
        target = fixtures_dir / filename
        saved = target.read_text(encoding="utf-8")
        target.write_text(clean_module, encoding="utf-8")
        errors = mod.check_positive_controls(ruff_bin, tmp_path)
        assert any(filename in err and api in err for err in errors), (filename, api, errors)
        target.write_text(saved, encoding="utf-8")

    # Breaking scripts/ruff.toml exemption in either direction fails.
    scripts_cfg = tmp_path / "scripts" / "ruff.toml"
    original_scripts_cfg = scripts_cfg.read_text(encoding="utf-8")

    scripts_cfg.write_text(
        original_scripts_cfg + '\n"subprocess".msg = "re-banned"\n',
        encoding="utf-8",
    )
    sub_errors = mod.check_positive_controls(ruff_bin, tmp_path)
    assert any("banned_subprocess.py" in err for err in sub_errors), sub_errors

    scripts_cfg.write_text(
        "\n".join(
            line for line in original_scripts_cfg.splitlines() if not line.startswith('"asyncio"')
        )
        + "\n",
        encoding="utf-8",
    )
    aio_errors = mod.check_positive_controls(ruff_bin, tmp_path)
    assert any("banned_asyncio.py" in err for err in aio_errors), aio_errors


@pytest.mark.parametrize(
    "fixture_name",
    [
        "copyright_missing.py",
        "copyright_wrong_holder.py",
        "copyright_missing_spdx.py",
        "copyright_in_docstring.py",
    ],
)
def test_py_lint_controls_fail_when_copyright_fixture_is_fixed(
    tmp_path: Path,
    fixture_name: str,
) -> None:
    """Fixing any single CPY001 fixture causes py-lint positive controls to fail."""
    mod = _load_script("check_py_lint.py")
    _make_mini_repo(tmp_path)
    ruff_bin = _tool_bin("ruff")

    target = tmp_path / "tests" / "fixtures" / "py-lint-violation" / fixture_name
    target.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Fixed copyright."""\n',
        encoding="utf-8",
    )
    errors = mod.check_positive_controls(ruff_bin, tmp_path)
    assert any(fixture_name in err for err in errors), errors


def test_py_lint_fails_when_root_is_dropped(tmp_path: Path) -> None:
    """Over-broad ruff exclude dropping a real root file fails `check_ruff_discovered_files`."""
    mod = _load_script("check_py_lint.py")
    _make_mini_repo(tmp_path)
    ruff_bin = _tool_bin("ruff")

    assert mod.check_ruff_discovered_files(ruff_bin, tmp_path) == []

    ruff_cfg = tmp_path / "ruff.toml"
    ruff_cfg.write_text(
        ruff_cfg.read_text(encoding="utf-8").replace(
            'extend-exclude = ["tests/fixtures/py-lint-violation"]',
            'extend-exclude = ["tests/fixtures/py-lint-violation", "scripts"]',
        ),
        encoding="utf-8",
    )
    errors = mod.check_ruff_discovered_files(ruff_bin, tmp_path)
    assert any("scripts/check.py" in err for err in errors), errors


@pytest.mark.anyio
async def test_py_typecheck_controls_pass_on_real_repo() -> None:
    """Real repo passes mypy root coverage and strict-mode positive control."""
    proc = await anyio.run_process(
        [sys.executable, str(SCRIPTS_DIR / "check_py_typecheck.py")],
        cwd=REPO_ROOT,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")


def test_py_typecheck_control_requires_strict_diagnostic_at_expected_line(
    tmp_path: Path,
) -> None:
    """Mypy control rejects fixed file, non-strict error, and exit-2 syntax/usage error."""
    mod = _load_script("check_py_typecheck.py")
    _make_mini_repo(tmp_path)
    mypy_bin = _tool_bin("mypy")
    mypy_fixture = tmp_path / "tests" / "fixtures" / "py-lint-violation" / "mypy.py"

    assert mod.check_mypy_positive_control(mypy_bin, tmp_path) == []

    # Fixed file fails control.
    mypy_fixture.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Fixed."""\n\n\n'
        "def ok(value: int) -> int:\n"
        '    """Typed."""\n'
        "    return value\n",
        encoding="utf-8",
    )
    assert mod.check_mypy_positive_control(mypy_bin, tmp_path)

    # Unrelated non-strict error does not count.
    mypy_fixture.write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Non-strict error only."""\n\n\n'
        'BAD: int = "wrong"\n',
        encoding="utf-8",
    )
    assert mod.check_mypy_positive_control(mypy_bin, tmp_path)

    # Syntax error (mypy exit 2) does not count.
    mypy_fixture.write_text("def broken(:\n", encoding="utf-8")
    errors = mod.check_mypy_positive_control(mypy_bin, tmp_path)
    assert any("got 2" in err for err in errors), errors


def test_py_typecheck_fails_when_root_is_dropped(tmp_path: Path) -> None:
    """Over-broad mypy exclude or narrowed `files` dropping a real root fails."""
    mod = _load_script("check_py_typecheck.py")
    _make_mini_repo(tmp_path)
    mypy_bin = _tool_bin("mypy")

    assert mod.check_mypy_discovered_files(mypy_bin, tmp_path) == []

    mypy_cfg = tmp_path / "mypy.ini"
    original_cfg = mypy_cfg.read_text(encoding="utf-8")
    mypy_cfg.write_text(
        original_cfg.replace(
            "exclude = ^tests/fixtures/py-lint-violation/",
            r"exclude = ^tests/fixtures/py-lint-violation/|scripts/check\.py",
        ),
        encoding="utf-8",
    )
    errors = mod.check_mypy_discovered_files(mypy_bin, tmp_path)
    assert any("scripts/check.py" in err for err in errors), errors

    mypy_cfg.write_text(
        original_cfg.replace("files = src, tests, scripts", "files = src, tests"),
        encoding="utf-8",
    )
    errors = mod.check_mypy_discovered_files(mypy_bin, tmp_path)
    assert any("scripts/check.py" in err for err in errors), errors


def test_py_typecheck_rejects_per_module_strict_relaxation(tmp_path: Path) -> None:
    """Weakening strict flags in `[mypy-src.*]` fails `check_mypy_config_invariants`."""
    mod = _load_script("check_py_typecheck.py")
    _make_mini_repo(tmp_path)
    assert mod.check_mypy_config_invariants(tmp_path) == []

    mypy_cfg = tmp_path / "mypy.ini"
    mypy_cfg.write_text(
        mypy_cfg.read_text(encoding="utf-8")
        + "\n[mypy-transect_firth.*]\ndisallow_untyped_defs = False\n",
        encoding="utf-8",
    )
    errors = mod.check_mypy_config_invariants(tmp_path)
    assert any("disallow_untyped_defs" in err for err in errors), errors
