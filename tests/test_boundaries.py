# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Tests for tach module boundaries, external dependency checks, and positive controls."""

import importlib.util
import json
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest

from git_helpers import ProcessResult, isolated_git_env

if TYPE_CHECKING:
    from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
CHECK_BOUNDARIES_SCRIPT = SCRIPTS_DIR / "check_boundaries.py"
TACH_TOML = REPO_ROOT / "tach.toml"
PYPROJECT_TOML = REPO_ROOT / "pyproject.toml"
UV_LOCK = REPO_ROOT / "uv.lock"
JUSTFILE = REPO_ROOT / "Justfile"
PRE_COMMIT_CONFIG = REPO_ROOT / ".pre-commit-config.yaml"

_EXACT_TACH_PIN_RE = re.compile(r"^tach==(\d+\.\d+\.\d+)$")
_MIN_BOUNDARY_UV_COMMANDS = 3


def _load_check_boundaries() -> ModuleType:
    """Load `scripts/check_boundaries.py` as a module without mutating `sys.path`.

    Returns:
        Imported `check_boundaries` script module.
    """
    assert CHECK_BOUNDARIES_SCRIPT.is_file(), f"missing script: {CHECK_BOUNDARIES_SCRIPT}"
    spec = importlib.util.spec_from_file_location("check_boundaries", CHECK_BOUNDARIES_SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tool_bin(name: str) -> str:
    """Resolve a tool executable living beside the active Python interpreter.

    Returns:
        Absolute path to the requested executable.
    """
    resolved = shutil.which(name, path=str(Path(sys.executable).parent))
    assert resolved is not None, f"{name} executable not found beside {sys.executable}"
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


def _require_bin(name: str) -> str:
    """Resolve a required executable on PATH.

    Returns:
        Absolute path to the requested executable.
    """
    resolved = shutil.which(name)
    assert resolved is not None, f"{name} executable not found on PATH"
    return resolved


def _make_mini_repo(root: Path) -> Path:
    """Copy real `tach.toml`, `pyproject.toml`, and `src/` into a throwaway directory.

    Returns:
        Path to `root`.
    """
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TACH_TOML, root / "tach.toml")
    shutil.copy2(PYPROJECT_TOML, root / "pyproject.toml")
    shutil.copytree(
        REPO_ROOT / "src",
        root / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.py[cod]"),
    )
    return root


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


async def _run_proc(
    cmd: list[str],
    *,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> ProcessResult:
    """Run a child process via `anyio.run_process` with isolated environment.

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


async def _run_tach(cwd: Path, *args: str) -> ProcessResult:
    """Run the installed `tach` CLI in `cwd` with `NO_COLOR=1` via `anyio.run_process`.

    Returns:
        Decoded process returncode, stdout, and stderr.
    """
    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    proc = await anyio.run_process(
        [_tool_bin("tach"), *args],
        cwd=cwd,
        env=env,
        check=False,
    )
    return ProcessResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


# ------------------------------------------------ dependency pin & config ---


def test_tach_is_exact_pinned_dev_dependency_only() -> None:
    """`tach` is exact-pinned in `[dependency-groups].dev`, locked in `uv.lock`, not runtime."""
    pyproject = tomllib.loads(PYPROJECT_TOML.read_text(encoding="utf-8"))
    runtime_deps: list[str] = list(pyproject.get("project", {}).get("dependencies", []))
    assert all(not dep.lower().startswith("tach") for dep in runtime_deps), runtime_deps

    raw_dev = pyproject.get("dependency-groups", {}).get("dev", [])
    dev_deps: list[str] = [item for item in raw_dev if isinstance(item, str)]
    tach_specs = [spec for spec in dev_deps if spec.lower().startswith("tach")]
    assert len(tach_specs) == 1, f"expected one exact tach dev pin, got {tach_specs!r}"
    match = _EXACT_TACH_PIN_RE.match(tach_specs[0])
    assert match is not None, f"tach dev pin must be exact `tach==X.Y.Z`, got {tach_specs[0]!r}"
    pinned_version = match.group(1)

    lock_data = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))
    locked_tach = [
        pkg.get("version")
        for pkg in lock_data.get("package", [])
        if isinstance(pkg, dict) and pkg.get("name") == "tach"
    ]
    assert locked_tach == [pinned_version]


def test_tach_toml_matches_bootstrap_architecture() -> None:
    """`tach.toml` declares exact entrypoint/core layers, modules, interfaces, and strict rules."""
    assert TACH_TOML.is_file()
    cfg = tomllib.loads(TACH_TOML.read_text(encoding="utf-8"))

    assert cfg["source_roots"] == ["src"]
    assert cfg["exclude"] == ["**/__pycache__", "build/", "dist/", "tests/", "scripts/"]
    assert cfg["exact"] is True
    assert cfg["forbid_circular_dependencies"] is True
    assert cfg["layers_explicit_depends_on"] is True
    assert cfg["ignore_type_checking_imports"] is False
    assert cfg["root_module"] == "forbid"
    assert cfg["layers"] == ["entrypoint", "core"]
    assert cfg["modules"] == [
        {
            "path": "transect_firth.__main__",
            "layer": "entrypoint",
            "depends_on": ["transect_firth.cli"],
        },
        {
            "path": "transect_firth.cli",
            "layer": "entrypoint",
            "depends_on": ["transect_firth"],
        },
        {
            "path": "transect_firth",
            "layer": "core",
            "depends_on": [],
        },
    ]
    assert cfg["interfaces"] == [
        {
            "from": ["transect_firth"],
            "expose": ["__version__"],
        },
    ]
    assert cfg["rules"] == {
        "unused_ignore_directives": "error",
        "require_ignore_directive_reasons": "error",
        "unused_external_dependencies": "off",
    }


def test_justfile_boundaries_recipe_is_offline_and_part_of_check() -> None:
    """`just boundaries` runs `tach check`, `tach check-external`, and controls in `check`."""
    lines = JUSTFILE.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("boundaries:"))
    recipe_lines: list[str] = []
    for line in lines[start + 1 :]:
        if line and not line[0].isspace():
            break
        if line.strip():
            recipe_lines.append(line.strip())

    uv_lines = [line for line in recipe_lines if line.startswith("uv ")]
    assert len(uv_lines) >= _MIN_BOUNDARY_UV_COMMANDS, recipe_lines
    assert all("--frozen" in line.split() and "--offline" in line.split() for line in uv_lines), (
        uv_lines
    )
    assert any("tach check" in line and "check-external" not in line for line in uv_lines)
    assert any("tach check-external" in line for line in uv_lines)
    assert any("scripts/check_boundaries.py" in line for line in uv_lines)

    check_start = next(i for i, line in enumerate(lines) if line.startswith("check:"))
    check_block = "\n".join(lines[check_start:])
    assert "boundaries" in check_block


# ---------------------------------------------- real package & offline run ---


@pytest.mark.anyio
async def test_real_package_passes_tach_and_boundary_controls() -> None:
    """Real package passes `tach check`, `tach check-external`, controls, and `just boundaries`."""
    check_res = await _run_tach(REPO_ROOT, "check")
    assert check_res.returncode == 0, check_res.stdout + check_res.stderr

    ext_res = await _run_tach(REPO_ROOT, "check-external")
    assert ext_res.returncode == 0, ext_res.stdout + ext_res.stderr

    ctrl_proc = await anyio.run_process(
        [sys.executable, str(CHECK_BOUNDARIES_SCRIPT)],
        cwd=REPO_ROOT,
        check=False,
    )
    assert ctrl_proc.returncode == 0, ctrl_proc.stderr.decode("utf-8", errors="replace")

    just_proc = await anyio.run_process(
        [_just_bin(), "boundaries"],
        cwd=REPO_ROOT,
        env={**os.environ, "UV_OFFLINE": "1"},
        check=False,
    )
    assert just_proc.returncode == 0, just_proc.stdout.decode(
        "utf-8", errors="replace"
    ) + just_proc.stderr.decode("utf-8", errors="replace")
    assert not (REPO_ROOT / ".tach").exists()


# -------------------------------------------- config invariant regressions ---


@pytest.mark.parametrize(
    ("old", "new", "expected_fragment"),
    [
        ("exact = true", "exact = false", "exact"),
        (
            "forbid_circular_dependencies = true",
            "forbid_circular_dependencies = false",
            "circular",
        ),
        (
            "layers_explicit_depends_on = true",
            "layers_explicit_depends_on = false",
            "layers_explicit_depends_on",
        ),
        (
            "ignore_type_checking_imports = false",
            "ignore_type_checking_imports = true",
            "ignore_type_checking_imports",
        ),
        ('root_module = "forbid"', 'root_module = "ignore"', "root_module"),
        ('root_module = "forbid"', 'root_module = "allow"', "root_module"),
        ('layers = ["entrypoint", "core"]', 'layers = ["core", "entrypoint"]', "layers"),
        ('layers = ["entrypoint", "core"]', 'layers = ["core"]', "layers"),
        ('source_roots = ["src"]', "source_roots = []", "source_roots"),
        (
            'unused_ignore_directives = "error"',
            'unused_ignore_directives = "warn"',
            "unused_ignore_directives",
        ),
        (
            'require_ignore_directive_reasons = "error"',
            'require_ignore_directive_reasons = "off"',
            "require_ignore_directive_reasons",
        ),
    ],
)
def test_config_invariants_reject_weakened_tach_toml(
    tmp_path: Path,
    old: str,
    new: str,
    expected_fragment: str,
) -> None:
    """Weakening any strict boundary or rule setting in `tach.toml` fails config invariants."""
    mod = _load_check_boundaries()
    repo = _make_mini_repo(tmp_path / "weak-cfg")
    assert mod.check_tach_config_invariants(repo) == []

    cfg_path = repo / "tach.toml"
    original = cfg_path.read_text(encoding="utf-8")
    assert old in original
    cfg_path.write_text(original.replace(old, new, 1), encoding="utf-8")

    errors = mod.check_tach_config_invariants(repo)
    assert any(expected_fragment in err for err in errors), errors


def test_config_invariants_require_unused_external_error_when_runtime_deps_added(
    tmp_path: Path,
) -> None:
    """Once `[project].dependencies` is non-empty, `unused_external_dependencies` must be error."""
    mod = _load_check_boundaries()
    repo = _make_mini_repo(tmp_path / "runtime-dep")
    pyproject_path = repo / "pyproject.toml"
    pyproject_path.write_text(
        pyproject_path.read_text(encoding="utf-8").replace(
            "dependencies = []",
            'dependencies = ["anyio>=4.0"]',
            1,
        ),
        encoding="utf-8",
    )

    errors = mod.check_tach_config_invariants(repo)
    assert any("unused_external_dependencies" in err for err in errors), errors

    tach_path = repo / "tach.toml"
    tach_path.write_text(
        tach_path.read_text(encoding="utf-8").replace(
            'unused_external_dependencies = "off"',
            'unused_external_dependencies = "error"',
            1,
        ),
        encoding="utf-8",
    )
    assert mod.check_tach_config_invariants(repo) == []


def test_config_invariants_reject_stray_yaml_tach_configs(tmp_path: Path) -> None:
    """Stray `tach.yml` or `tach.yaml` files alongside `tach.toml` are rejected."""
    mod = _load_check_boundaries()
    for stray_name in ("tach.yml", "tach.yaml"):
        repo = _make_mini_repo(tmp_path / stray_name.replace(".", "_"))
        (repo / stray_name).write_text("modules: []\n", encoding="utf-8")
        errors = mod.check_tach_config_invariants(repo)
        assert any(stray_name in err for err in errors), errors


# ----------------------------------------- tach rule & control enforcement ---


@pytest.mark.anyio
async def test_core_importing_entrypoint_fails_tach_check_with_layer_error(
    tmp_path: Path,
) -> None:
    """Core (`transect_firth`) importing `transect_firth.cli` fails with a layer error."""
    repo = _make_mini_repo(tmp_path / "layer-violation")
    init_file = repo / "src" / "transect_firth" / "__init__.py"
    init_file.write_text(
        f"{init_file.read_text(encoding='utf-8')}\nimport transect_firth.cli\n",
        encoding="utf-8",
    )

    text_res = await _run_tach(repo, "check")
    assert text_res.returncode == 1
    combined = text_res.stdout + text_res.stderr
    assert "Layer 'core' ('transect_firth') is lower than layer 'entrypoint'" in combined

    json_res = await _run_tach(repo, "check", "--output", "json")
    assert json_res.returncode == 1
    entries = json.loads(json_res.stdout)
    assert any(
        entry.get("Located", {})
        .get("details", {})
        .get("Code", {})
        .get("LayerViolation", {})
        .get("usage_layer")
        == "core"
        for entry in entries
    ), entries


@pytest.mark.anyio
async def test_type_checking_import_interface_and_main_boundaries_are_enforced(
    tmp_path: Path,
) -> None:
    """`TYPE_CHECKING` imports, core interfaces, `__main__` isolation, and `<root>` fail check."""
    # 1. TYPE_CHECKING-only core -> entrypoint import fails.
    tc_repo = _make_mini_repo(tmp_path / "type-checking")
    tc_init = tc_repo / "src" / "transect_firth" / "__init__.py"
    tc_init.write_text(
        f"{tc_init.read_text(encoding='utf-8')}\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    import transect_firth.cli\n",
        encoding="utf-8",
    )
    tc_res = await _run_tach(tc_repo, "check")
    assert tc_res.returncode == 1
    assert "Layer 'core' ('transect_firth') is lower than layer 'entrypoint'" in (
        tc_res.stdout + tc_res.stderr
    )

    # 2. Entrypoint importing unexposed core symbol fails interface check.
    iface_repo = _make_mini_repo(tmp_path / "interface")
    iface_cli = iface_repo / "src" / "transect_firth" / "cli.py"
    iface_cli.write_text(
        f"{iface_cli.read_text(encoding='utf-8')}\nfrom transect_firth import _version\n",
        encoding="utf-8",
    )
    iface_res = await _run_tach(iface_repo, "check")
    assert iface_res.returncode == 1
    assert "not part of the public interface" in (iface_res.stdout + iface_res.stderr)

    # 3. `__main__` importing core directly (bypassing `cli`) fails.
    main_repo = _make_mini_repo(tmp_path / "main-direct")
    main_file = main_repo / "src" / "transect_firth" / "__main__.py"
    main_file.write_text(
        f"{main_file.read_text(encoding='utf-8')}\nfrom transect_firth import __version__\n",
        encoding="utf-8",
    )
    main_res = await _run_tach(main_repo, "check")
    assert main_res.returncode == 1
    assert "cannot depend on 'transect_firth'" in (main_res.stdout + main_res.stderr)

    # 4. Unregistered root module under `src/` cannot depend on `transect_firth`.
    root_repo = _make_mini_repo(tmp_path / "root-forbid")
    (root_repo / "src" / "stray.py").write_text(
        "from transect_firth import __version__\n",
        encoding="utf-8",
    )
    root_res = await _run_tach(root_repo, "check")
    assert root_res.returncode == 1
    assert "<root>" in (root_res.stdout + root_res.stderr)


@pytest.mark.anyio
@pytest.mark.parametrize("package_name", ["requests", "anyio"])
async def test_undeclared_third_party_or_dev_import_fails_tach_check_external(
    tmp_path: Path,
    package_name: str,
) -> None:
    """Importing an undeclared third-party or dev-only dependency fails `tach check-external`."""
    repo = _make_mini_repo(tmp_path / f"ext-{package_name}")
    init_file = repo / "src" / "transect_firth" / "__init__.py"
    init_file.write_text(
        f"{init_file.read_text(encoding='utf-8')}\nimport {package_name}\n",
        encoding="utf-8",
    )

    res = await _run_tach(repo, "check-external")
    assert res.returncode == 1
    assert f"Dependency '{package_name}' is not declared in package 'transect-firth'" in (
        res.stdout + res.stderr
    )


@pytest.mark.anyio
async def test_tach_ignore_requires_reason_and_forbids_unused_directives(tmp_path: Path) -> None:
    """Reasonless and unused `# tach-ignore` directives fail; used reasoned directives pass."""
    # 1. Missing reason fails.
    for idx, directive in enumerate(
        (
            "# tach-ignore",
            "# tach-ignore transect_firth.cli",
            "# tach-ignore() transect_firth.cli",
        ),
    ):
        repo = _make_mini_repo(tmp_path / f"no-reason-{idx}")
        init_file = repo / "src" / "transect_firth" / "__init__.py"
        init_file.write_text(
            f"{init_file.read_text(encoding='utf-8')}\n{directive}\nimport transect_firth.cli\n",
            encoding="utf-8",
        )
        res = await _run_tach(repo, "check")
        assert res.returncode == 1
        assert "Ignore directive is missing a reason" in (res.stdout + res.stderr)

    # 2. Unused directive with a reason still fails.
    unused_repo = _make_mini_repo(tmp_path / "unused-ignore")
    unused_init = unused_repo / "src" / "transect_firth" / "__init__.py"
    unused_init.write_text(
        f"{unused_init.read_text(encoding='utf-8')}\n"
        "# tach-ignore(stale reason) transect_firth.cli\n"
        "from transect_firth import __version__\n",
        encoding="utf-8",
    )
    unused_res = await _run_tach(unused_repo, "check")
    assert unused_res.returncode == 1
    assert "Ignore directive is unused" in (unused_res.stdout + unused_res.stderr)

    # 3. Used directive WITH a reason passes.
    valid_repo = _make_mini_repo(tmp_path / "valid-ignore")
    valid_init = valid_repo / "src" / "transect_firth" / "__init__.py"
    valid_init.write_text(
        f"{valid_init.read_text(encoding='utf-8')}\n"
        "# tach-ignore(documented temporary exception) transect_firth.cli\n"
        "import transect_firth.cli\n",
        encoding="utf-8",
    )
    valid_res = await _run_tach(valid_repo, "check")
    assert valid_res.returncode == 0, valid_res.stdout + valid_res.stderr


def test_positive_controls_do_not_mutate_src(tmp_path: Path) -> None:
    """Running positive controls succeeds on a clean repo without modifying `src/`."""
    mod = _load_check_boundaries()
    clean_repo = _make_mini_repo(tmp_path / "clean")
    src_before = {
        p.relative_to(clean_repo / "src").as_posix(): p.read_bytes()
        for p in sorted((clean_repo / "src").rglob("*"))
        if p.is_file()
    }
    assert mod.check_boundary_positive_controls(_tool_bin("tach"), clean_repo) == []
    src_after = {
        p.relative_to(clean_repo / "src").as_posix(): p.read_bytes()
        for p in sorted((clean_repo / "src").rglob("*"))
        if p.is_file()
    }
    assert src_after == src_before


@pytest.mark.parametrize(
    ("label", "old", "new", "expected_fragments"),
    [
        (
            "exclude-src",
            '"scripts/"]',
            '"scripts/", "src/"]',
            ("core->entrypoint control", "check-external"),
        ),
        (
            "exclude-requests",
            'unused_external_dependencies = "off"\n',
            'unused_external_dependencies = "off"\n\n[external]\nexclude = ["requests"]\n',
            ("check-external",),
        ),
        (
            "disable-ignore-reasons",
            'require_ignore_directive_reasons = "error"',
            'require_ignore_directive_reasons = "off"',
            ("MissingIgnoreDirectiveReason",),
        ),
        (
            "disable-unused-ignore",
            'unused_ignore_directives = "error"',
            'unused_ignore_directives = "off"',
            ("UnusedIgnoreDirective",),
        ),
        (
            "ignore-type-checking",
            "ignore_type_checking_imports = false",
            "ignore_type_checking_imports = true",
            ("TYPE_CHECKING",),
        ),
        (
            "remove-interfaces",
            '[[interfaces]]\nfrom = ["transect_firth"]\nexpose = ["__version__"]\n',
            "",
            ("PrivateDependency",),
        ),
    ],
)
def test_positive_controls_fail_when_tach_rules_are_silenced(
    tmp_path: Path,
    label: str,
    old: str,
    new: str,
    expected_fragments: tuple[str, ...],
) -> None:
    """Meta-controls: `check_boundary_positive_controls` fails when `tach.toml` stops firing."""
    mod = _load_check_boundaries()
    repo = _make_mini_repo(tmp_path / label)
    cfg = repo / "tach.toml"
    original = cfg.read_text(encoding="utf-8")
    assert old in original
    cfg.write_text(original.replace(old, new, 1), encoding="utf-8")

    errors = mod.check_boundary_positive_controls(_tool_bin("tach"), repo)
    for fragment in expected_fragments:
        assert any(fragment in err for err in errors), (label, fragment, errors)


# ------------------------------------------------------- prek commit hook ---


async def _init_commit_hook_repo(repo: Path) -> Path:
    """Create a temporary git repo with the repository's hooks and offline `.venv`.

    Returns:
        Path to the initialized temporary repository root.
    """
    await anyio.Path(repo).mkdir(parents=True, exist_ok=True)
    git_bin = _require_bin("git")
    for args in (
        ("init",),
        ("config", "user.name", "Test User"),
        ("config", "user.email", "test@example.com"),
    ):
        res = await _run_proc([git_bin, *args], cwd=repo)
        assert res.returncode == 0, res.stdout + res.stderr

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
        shutil.copytree(
            REPO_ROOT / folder,
            repo / folder,
            ignore=shutil.ignore_patterns("__pycache__", "*.py[cod]"),
        )
    tests_dir = repo / "tests"
    await anyio.Path(tests_dir).mkdir()
    (tests_dir / "test_smoke.py").write_text(
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Minimal smoke test."""\n\n\n'
        "def test_ok() -> None:\n"
        '    """Pass trivially."""\n'
        "    assert True\n",
        encoding="utf-8",
    )

    sync_res = await _run_proc(
        [_require_bin("uv"), "sync", "--locked", "--offline", "--quiet"],
        cwd=repo,
        extra_env={"UV_PROJECT_ENVIRONMENT": str(repo / ".venv")},
    )
    assert sync_res.returncode == 0, sync_res.stdout + sync_res.stderr

    for commit_args in (("add", "-A"), ("commit", "--no-verify", "-m", "initial")):
        res = await _run_proc([git_bin, *commit_args], cwd=repo)
        assert res.returncode == 0, res.stdout + res.stderr

    install_res = await _run_proc(
        [sys.executable, str(repo / "scripts" / "install_hooks.py"), "--skip-prepare"],
        cwd=repo,
    )
    assert install_res.returncode == 0, install_res.stdout + install_res.stderr
    return repo


async def _assert_commit_boundaries_hook(  # ruff: ignore[too-many-arguments]  explicit repo, file, content, message, env, and expectations
    repo: Path,
    rel_path: str,
    content: str,
    message: str,
    path_env: dict[str, str],
    *,
    expect_ok: bool,
    status_pattern: str,
    detail_substring: str | None = None,
) -> None:
    """Stage `content` at `rel_path`, commit, and assert the `boundaries` hook outcome."""
    git_bin = _require_bin("git")
    await anyio.Path(repo / rel_path).write_text(content, encoding="utf-8")
    add_res = await _run_proc([git_bin, "add", rel_path], cwd=repo)
    assert add_res.returncode == 0, add_res.stdout + add_res.stderr
    res = await _run_proc([git_bin, "commit", "-m", message], cwd=repo, extra_env=path_env)
    output = res.stdout + res.stderr
    if expect_ok:
        assert res.returncode == 0, output
    else:
        assert res.returncode != 0, output
    assert re.search(status_pattern, output), output
    if detail_substring is not None:
        assert detail_substring in output, output


@pytest.mark.anyio
async def test_boundaries_prek_hook_fires_on_python_tach_toml_and_pyproject_commits(
    tmp_path: Path,
) -> None:
    """The `boundaries` prek hook fires on Python, `tach.toml`, and `pyproject.toml` commits."""
    repo = await _init_commit_hook_repo(tmp_path / "hook-repo")
    path_env = {"PATH": f"{Path(_just_bin()).parent}{os.pathsep}{_clean_env()['PATH']}"}

    # 1. Python file with core -> entrypoint violation passes ruff/mypy and fails `boundaries`.
    await _assert_commit_boundaries_hook(
        repo,
        "src/transect_firth/core_probe.py",
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Core module illegally importing the entrypoint."""\n\n'
        "from transect_firth.cli import build_parser\n\n"
        "PARSER_BUILDER: object = build_parser\n",
        "core imports cli",
        path_env,
        expect_ok=False,
        status_pattern=r"tach module boundaries\.+Failed",
        detail_substring="Layer 'core' ('transect_firth') is lower than layer 'entrypoint'",
    )
    await _assert_commit_boundaries_hook(
        repo,
        "src/transect_firth/core_probe.py",
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Clean core module with no entrypoint import."""\n\n'
        "MARKER: int = 1\n",
        "clean python change",
        path_env,
        expect_ok=True,
        status_pattern=r"tach module boundaries\.+Passed",
    )

    # 2. `tach.toml` change weakening `exact = true` is blocked, then passes once restored.
    original_tach = (repo / "tach.toml").read_text(encoding="utf-8")
    await _assert_commit_boundaries_hook(
        repo,
        "tach.toml",
        original_tach.replace("exact = true", "exact = false", 1),
        "weaken tach config",
        path_env,
        expect_ok=False,
        status_pattern=r"tach module boundaries\.+Failed",
        detail_substring="exact",
    )
    await _assert_commit_boundaries_hook(
        repo,
        "tach.toml",
        f"{original_tach}# valid tach comment\n",
        "clean tach config change",
        path_env,
        expect_ok=True,
        status_pattern=r"tach module boundaries\.+Passed",
    )

    # 3. `pyproject.toml` adding runtime dep without unused_external=error is blocked, then passes.
    original_pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8")
    await _assert_commit_boundaries_hook(
        repo,
        "pyproject.toml",
        original_pyproject.replace("dependencies = []", 'dependencies = ["anyio>=4.0"]', 1),
        "runtime dep without unused check",
        path_env,
        expect_ok=False,
        status_pattern=r"tach module boundaries\.+Failed",
        detail_substring="unused_external_dependencies",
    )
    await _assert_commit_boundaries_hook(
        repo,
        "pyproject.toml",
        f"{original_pyproject}# clean pyproject comment\n",
        "clean pyproject change",
        path_env,
        expect_ok=True,
        status_pattern=r"tach module boundaries\.+Passed",
    )

    # 4. Non-matching file (`README.md`) skips `boundaries`.
    await _assert_commit_boundaries_hook(
        repo,
        "README.md",
        "# transect-firth\n\nUpdated.\n",
        "docs only",
        path_env,
        expect_ok=True,
        status_pattern=r"tach module boundaries\.+\(no files to check\)Skipped",
    )
