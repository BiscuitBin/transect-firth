# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Run tach boundary checks, config invariant guards, and throwaway positive controls offline."""

import argparse
import ast
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
import tomllib
import unicodedata
from itertools import starmap
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
SCOPE_ENV_VAR = "TRANSECT_FIRTH_HOOK_SCOPE"
UNDECLARED_EXTERNAL_PROBE = "requests"
PRIVATE_SYMBOL_PROBE = "_TACH_PRIVATE_BOUNDARY_PROBE"
ALLOWED_EXTERNAL_EXCLUDES: frozenset[str] = frozenset()
_STAGE_META_MIN_FIELDS = 3
_GETATTR_MIN_ARGS = 2
_REGULAR_FILE_MODES: frozenset[str] = frozenset({"100644", "100755"})
_SYMLINK_MODE = "120000"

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
    },
)

_FORBIDDEN_TACH_FILENAMES: frozenset[str] = frozenset(
    {
        "tach.yml",
        "tach.yaml",
        "tach.domain.toml",
        "tach.domain.yml",
        "tach.domain.yaml",
        ".tach.toml",
    },
)
_REQUIREMENTS_FILENAME_RE = re.compile(r"^requirements[^/]*\.txt$", re.IGNORECASE)
_ALLOWED_IMPORTLIB_SUBMODULES: frozenset[str] = frozenset({"metadata", "resources"})
_FORBIDDEN_DYNAMIC_MODULES: frozenset[str] = frozenset(
    {"runpy", "zipimport", "_imp", "imp", "pydoc"},
)
_FORBIDDEN_DYNAMIC_ATTRS: frozenset[str] = frozenset(
    {
        "__import__",
        "import_module",
        "spec_from_file_location",
        "spec_from_loader",
        "module_from_spec",
        "find_spec",
        "exec_module",
        "load_module",
        "create_module",
        "run_module",
        "run_path",
        "resolve_name",
    },
)
_TACH_IGNORE_DIRECTIVE_RE = re.compile(
    r"#\s*tach-ignore(?:\((?P<reason>[^)]*)\)|(?=$|[^A-Za-z0-9_-]))",
)

_GIT_REPO_ENV_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_GRAFT_FILE",
    "GIT_REPLACE_REF_BASE",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
)

_TACH_STRIPPED_ENV_VARS: tuple[str, ...] = (
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "TACH_CACHE_DIR",
    *_GIT_REPO_ENV_VARS,
)


def _resolve_tool(name: str) -> str:
    """Resolve an executable beside the active interpreter before falling back to PATH.

    Returns:
        Absolute path to the requested executable.

    Raises:
        RuntimeError: If the executable cannot be found.
    """
    resolved = shutil.which(name, path=str(Path(sys.executable).parent))
    if resolved is None:
        resolved = shutil.which(name)
    if resolved is None:
        msg = f"boundaries: {name} executable not found"
        raise RuntimeError(msg)
    return str(Path(resolved).resolve())


def _require_tach() -> str:
    """Resolve the `tach` executable living beside the active Python interpreter.

    Returns:
        Absolute path to `tach`.
    """
    return _resolve_tool("tach")


def _tach_env() -> dict[str, str]:
    """Build an isolated deterministic environment for running `tach` subprocesses.

    Strips ambient Python/virtualenv/cache/Git overrides so `tach` never inherits
    unrelated interpreter state or repository redirections.

    Returns:
        Sanitized copy of `os.environ` with `NO_COLOR=1`.
    """
    env = os.environ.copy()
    for var in _TACH_STRIPPED_ENV_VARS:
        env.pop(var, None)
    env["NO_COLOR"] = "1"
    return env


def _run_git(
    git_bin: str,
    cwd: Path,
    *args: str,
    preserve_repo_env: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run a Git command with or without active hook `GIT_*` variables.

    Returns:
        Completed process capturing raw stdout and stderr bytes.
    """
    env = os.environ.copy()
    if not preserve_repo_env:
        for var in _GIT_REPO_ENV_VARS:
            env.pop(var, None)
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )


def _is_boundary_relevant_path(rel_path: str) -> bool:
    """Return whether `rel_path` affects tach checks or stray-config detection.

    Returns:
        `True` if `rel_path` lives under `src/` or names a tach/pyproject/requirements file.
    """
    normalized = rel_path.replace("\\", "/")
    if normalized.startswith("src/"):
        return True
    name = posixpath.basename(normalized)
    if name in _FORBIDDEN_TACH_FILENAMES or name in {"tach.toml", "pyproject.toml"}:
        return True
    return bool(_REQUIREMENTS_FILENAME_RE.match(name))


def _is_forbidden_config_relpath(rel_path: str) -> str | None:
    """Return an error reason if `rel_path` is a disallowed tach or dependency manifest.

    Returns:
        Error message string if forbidden, or `None` when allowed.
    """
    normalized = rel_path.replace("\\", "/")
    name = posixpath.basename(normalized)
    if name in _FORBIDDEN_TACH_FILENAMES:
        return f"boundaries: stray tach configuration file {normalized} is forbidden"
    if name == "tach.toml" and normalized != "tach.toml":
        return f"boundaries: nested tach configuration file {normalized} is forbidden"
    if name == "pyproject.toml" and normalized != "pyproject.toml":
        return f"boundaries: nested pyproject.toml file {normalized} is forbidden"
    if _REQUIREMENTS_FILENAME_RE.match(name) and (
        "/" not in normalized or normalized.startswith("src/")
    ):
        return (
            f"boundaries: requirements file {normalized} is forbidden "
            "(declare runtime dependencies only in root pyproject.toml)"
        )
    return None


def _walk_repo_files(repo_root: Path) -> list[Path]:
    """Walk `repo_root` skipping caches/venvs while recording broken symlinks safely.

    Follows directory symlinks with `(st_dev, st_ino)` cycle detection so symlinked
    directories cannot hide nested configs.

    Returns:
        Sorted list of discovered file and symlink paths.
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
                    if child.is_symlink():
                        found.append(child)
                    continue
                dir_id = (st.st_dev, st.st_ino)
                if dir_id not in visited_dirs:
                    visited_dirs.add(dir_id)
                    stack.append(child)
            elif child.is_symlink() or child.is_file():
                found.append(child)
    return sorted(found)


def _check_stray_config_files(resolved_root: Path) -> list[str]:
    """Scan `resolved_root` for stray/nested tach, pyproject, or requirements files.

    Returns:
        List of violation messages; empty when clean.
    """
    errors: list[str] = []
    for path in _walk_repo_files(resolved_root):
        rel = path.relative_to(resolved_root).as_posix()
        reason = _is_forbidden_config_relpath(rel)
        if reason is not None:
            errors.append(reason)
    return errors


def _load_toml_file(path: Path, label: str) -> tuple[list[str], dict[str, object] | None]:
    """Read and parse a TOML file, returning errors instead of raising.

    Returns:
        Tuple of `(errors, parsed_dict_or_none)`.
    """
    if not path.is_file():
        return ([f"boundaries: missing {label} ({path.name})"], None)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return ([f"boundaries: failed to parse {label}: {exc}"], None)
    return ([], data)


def _normalize_source_root(raw_root: str) -> str:
    """Normalize a configured `source_roots` path to a clean POSIX relative form.

    Returns:
        Normalized path string (`.` for repository root).
    """
    cleaned = posixpath.normpath(raw_root.replace("\\", "/").strip())
    return cleaned.rstrip("/") if cleaned != "/" else "/"


def _check_source_roots(data: dict[str, object]) -> list[str]:
    """Verify `source_roots` includes `src` and contains no `.` or overlapping ancestors.

    Returns:
        List of violation messages; empty when valid.
    """
    source_roots = data.get("source_roots")
    if (
        not isinstance(source_roots, list)
        or not source_roots
        or not all(isinstance(item, str) for item in source_roots)
    ):
        msg = (
            "boundaries: tach.toml source_roots must be a non-empty list of strings, "
            f"got {source_roots!r}"
        )
        return [msg]

    normalized = [_normalize_source_root(str(item)) for item in source_roots]
    errors: list[str] = []
    if "src" not in normalized:
        errors.append(
            f"boundaries: tach.toml source_roots must include 'src', got {source_roots!r}",
        )
    errors.extend(
        f"boundaries: tach.toml source_roots must not contain repo root or parent path {root!r}"
        for root in normalized
        if root in {".", "", "/"} or root.startswith("..")
    )
    seen: set[str] = set()
    for root in normalized:
        if root in seen:
            errors.append(f"boundaries: tach.toml source_roots has duplicate entry {root!r}")
        seen.add(root)
    for idx, left in enumerate(normalized):
        errors.extend(
            f"boundaries: tach.toml source_roots has overlapping entries {left!r} and {right!r}"
            for right in normalized[idx + 1 :]
            if left.startswith(f"{right}/") or right.startswith(f"{left}/")
        )
    return errors


def _check_layers_and_flags(data: dict[str, object]) -> tuple[list[str], list[str]]:
    """Verify strict flags and `layers` order (`entrypoint` above `core`).

    Returns:
        Tuple of `(errors, validated_layers_list)`.
    """
    errors = _check_source_roots(data)

    required_bools: tuple[tuple[str, bool], ...] = (
        ("exact", True),
        ("forbid_circular_dependencies", True),
        ("layers_explicit_depends_on", True),
        ("ignore_type_checking_imports", False),
    )
    errors.extend(
        f"boundaries: tach.toml must set {key} = {str(expected).lower()}, got {data.get(key)!r}"
        for key, expected in required_bools
        if data.get(key) is not expected
    )

    if data.get("root_module") != "forbid":
        actual_root = data.get("root_module")
        errors.append(
            f"boundaries: tach.toml must set root_module = 'forbid', got {actual_root!r}",
        )

    layers = data.get("layers")
    if not isinstance(layers, list) or not all(isinstance(item, str) for item in layers):
        errors.append(f"boundaries: tach.toml layers must be a list of strings, got {layers!r}")
        return (errors, [])

    layer_names = [str(item) for item in layers]
    if "entrypoint" not in layer_names or "core" not in layer_names:
        errors.append(
            "boundaries: tach.toml layers must declare both 'entrypoint' and 'core', "
            f"got {layer_names!r}",
        )
    elif layer_names.index("entrypoint") >= layer_names.index("core"):
        errors.append(
            "boundaries: tach.toml layers must place 'entrypoint' above 'core' "
            f"(highest first), got {layer_names!r}",
        )
    return (errors, layer_names)


def _validate_single_module(
    entry: dict[str, object],
    layer_names: list[str],
) -> tuple[str | None, list[str]]:
    """Validate one `[[modules]]` entry for explicit `depends_on`, layer, and strictness.

    Returns:
        Tuple of `(module_path_or_none, error_messages)`.
    """
    errors: list[str] = []
    path_val = entry.get("path")
    if not isinstance(path_val, str) or not path_val.strip():
        return (None, [f"boundaries: tach.toml [[modules]] entry missing path: {entry!r}"])

    if entry.get("unchecked") is True:
        errors.append(f"boundaries: tach.toml module {path_val!r} must not set unchecked = true")
    if entry.get("utility") is True:
        errors.append(f"boundaries: tach.toml module {path_val!r} must not set utility = true")

    layer = entry.get("layer")
    if not isinstance(layer, str) or (layer_names and layer not in layer_names):
        errors.append(
            f"boundaries: tach.toml module {path_val!r} must declare a valid layer "
            f"from {layer_names!r}, got {layer!r}",
        )

    depends_on = entry.get("depends_on")
    if not isinstance(depends_on, list):
        errors.append(
            f"boundaries: tach.toml module {path_val!r} must explicitly declare depends_on",
        )
    return (path_val, errors)


def _extract_dep_paths(raw_deps: object) -> list[str]:
    """Extract dependency module path strings from a tach `depends_on` list.

    Returns:
        List of dependency path strings.
    """
    if not isinstance(raw_deps, list):
        return []
    paths: list[str] = []
    for item in raw_deps:
        if isinstance(item, str):
            paths.append(item)
        elif isinstance(item, dict) and isinstance(item.get("path"), str):
            paths.append(str(item["path"]))
    return paths


def _check_external_excludes(data: dict[str, object]) -> list[str]:
    """Reject unallowlisted `[external].exclude` entries in `tach.toml`.

    Returns:
        List of violation messages; empty when valid.
    """
    external = data.get("external")
    if not isinstance(external, dict):
        return []
    ext_exclude = external.get("exclude")
    if not isinstance(ext_exclude, list):
        return []
    disallowed = [str(item) for item in ext_exclude if str(item) not in ALLOWED_EXTERNAL_EXCLUDES]
    if not disallowed:
        return []
    msg = (
        f"boundaries: tach.toml [external].exclude contains unallowlisted packages: {disallowed!r}"
    )
    return [msg]


def _check_required_bootstrap_modules(by_path: dict[str, dict[str, object]]) -> list[str]:
    """Verify `transect_firth.__main__`, `transect_firth.cli`, and `transect_firth` layer rules.

    Returns:
        List of violation messages; empty when valid.
    """
    errors: list[str] = []
    required_layers = (
        ("transect_firth.__main__", "entrypoint"),
        ("transect_firth.cli", "entrypoint"),
        ("transect_firth", "core"),
    )
    for mod_name, expected_layer in required_layers:
        entry = by_path.get(mod_name)
        if entry is None:
            errors.append(f"boundaries: tach.toml must declare module {mod_name!r}")
        elif entry.get("layer") != expected_layer:
            errors.append(f"boundaries: {mod_name!r} must belong to layer {expected_layer!r}")

    main_mod = by_path.get("transect_firth.__main__")
    if main_mod is not None and _extract_dep_paths(main_mod.get("depends_on")) != [
        "transect_firth.cli",
    ]:
        errors.append(
            "boundaries: 'transect_firth.__main__' must depend solely on ['transect_firth.cli']",
        )
    return errors


def _check_modules_and_external(
    data: dict[str, object],
    layer_names: list[str],
) -> list[str]:
    """Verify `[[modules]]` strictness, `__main__` isolation, and `[external].exclude`.

    Returns:
        List of violation messages; empty when valid.
    """
    errors = _check_external_excludes(data)
    raw_modules = data.get("modules")
    if not isinstance(raw_modules, list) or not raw_modules:
        return [*errors, "boundaries: tach.toml must declare [[modules]] entries"]

    by_path: dict[str, dict[str, object]] = {}
    for item in raw_modules:
        if not isinstance(item, dict):
            errors.append(f"boundaries: tach.toml [[modules]] entry must be a table: {item!r}")
            continue
        mod_path, mod_errors = _validate_single_module(item, layer_names)
        errors.extend(mod_errors)
        if mod_path is not None:
            by_path[mod_path] = item

    errors.extend(_check_required_bootstrap_modules(by_path))
    return errors


def _check_rules_and_runtime_deps(
    data: dict[str, object],
    pyproject_data: dict[str, object] | None,
) -> list[str]:
    """Verify `[rules]` settings, including `unused_external_dependencies` when deps exist.

    Returns:
        List of violation messages; empty when valid.
    """
    rules = data.get("rules")
    if not isinstance(rules, dict):
        return ["boundaries: tach.toml is missing the [rules] table"]

    errors = [
        f"boundaries: tach.toml [rules].{key} must be 'error', got {rules.get(key)!r}"
        for key in ("unused_ignore_directives", "require_ignore_directive_reasons")
        if rules.get(key) != "error"
    ]

    unused_ext = rules.get("unused_external_dependencies")
    if unused_ext not in {"off", "error"}:
        errors.append(
            "boundaries: tach.toml [rules].unused_external_dependencies must be 'off' "
            f"(bootstrap only) or 'error', got {unused_ext!r}",
        )

    project = pyproject_data.get("project") if isinstance(pyproject_data, dict) else None
    runtime_deps = project.get("dependencies") if isinstance(project, dict) else None
    has_runtime_deps = isinstance(runtime_deps, list) and len(runtime_deps) > 0
    if has_runtime_deps and unused_ext != "error":
        errors.append(
            "boundaries: pyproject.toml declares runtime dependencies, so tach.toml "
            "[rules].unused_external_dependencies must be set to 'error'",
        )
    return errors


def check_tach_config_invariants(repo_root: Path) -> list[str]:
    """Verify `tach.toml` keeps strict boundary, layer, module, external, and ignore settings.

    Returns:
        List of configuration violation messages; empty when valid.
    """
    resolved_root = repo_root.resolve()
    errors = _check_stray_config_files(resolved_root)

    tach_errors, tach_data = _load_toml_file(resolved_root / "tach.toml", "tach.toml")
    pyproject_errors, pyproject_data = _load_toml_file(
        resolved_root / "pyproject.toml",
        "pyproject.toml",
    )
    errors.extend(tach_errors)
    errors.extend(pyproject_errors)
    if tach_data is None:
        return errors

    layer_errors, layer_names = _check_layers_and_flags(tach_data)
    errors.extend(layer_errors)
    errors.extend(_check_modules_and_external(tach_data, layer_names))
    errors.extend(_check_rules_and_runtime_deps(tach_data, pyproject_data))
    return errors


def _stage_throwaway_copy(repo_root: Path, dest: Path) -> list[str]:
    """Copy `tach.toml`, `pyproject.toml`, and `src/` into a fresh throwaway directory.

    Returns:
        List of staging error messages; empty on success.
    """
    errors: list[str] = []
    for filename in ("tach.toml", "pyproject.toml"):
        src_file = repo_root / filename
        if not src_file.is_file():
            errors.append(f"boundaries: missing {filename} for positive control")
        else:
            shutil.copy2(src_file, dest / filename)

    src_dir = repo_root / "src"
    if not src_dir.is_dir():
        errors.append("boundaries: missing src/ directory for positive control")
    else:
        shutil.copytree(
            src_dir,
            dest / "src",
            ignore=shutil.ignore_patterns("__pycache__", "*.py[cod]"),
        )
    return errors


def _append_source(path: Path, snippet: str) -> None:
    """Append Python source lines to `path`, guaranteeing a separating newline."""
    existing = path.read_text(encoding="utf-8")
    separator = "\n" if existing.endswith("\n") else "\n\n"
    path.write_text(f"{existing}{separator}{snippet}", encoding="utf-8")


def _run_tach_check_json(
    tach_bin: str,
    cwd: Path,
) -> tuple[int, list[dict[str, object]], str]:
    """Execute `tach check --output json` in `cwd` and decode structured diagnostics.

    Returns:
        Tuple of `(returncode, decoded_entries, combined_text)`.
    """
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved tach executable, fixed args, throwaway temp dir outside worktree
        [tach_bin, "check", "--output", "json"],
        cwd=cwd,
        env=_tach_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (proc.stdout + proc.stderr).strip()
    if not proc.stdout.strip():
        return (proc.returncode, [], combined)
    try:
        loaded = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return (proc.returncode, [], combined)
    if not isinstance(loaded, list):
        return (proc.returncode, [], combined)
    entries = [item for item in loaded if isinstance(item, dict)]
    return (proc.returncode, entries, combined)


def _extract_code_errors(
    entries: list[dict[str, object]],
) -> list[tuple[str, str, object]]:
    """Extract `(file_path, error_variant, payload)` tuples from `tach check --output json`.

    Returns:
        List of `(normalized_file_path, variant_name, variant_payload)` tuples.
    """
    extracted: list[tuple[str, str, object]] = []
    for entry in entries:
        located = entry.get("Located")
        if not isinstance(located, dict):
            continue
        file_path = str(located.get("file_path", "")).replace("\\", "/")
        details = located.get("details")
        if not isinstance(details, dict):
            continue
        code = details.get("Code")
        if not isinstance(code, dict):
            continue
        for variant, payload in code.items():
            extracted.append((file_path, str(variant), payload))
    return extracted


def _run_control_in_throwaway(
    repo_root: Path,
    mutate: Callable[[Path], str | None],
    verify: Callable[[Path], list[str]],
) -> list[str]:
    """Copy the project to an isolated temp directory, apply `mutate`, and run `verify`.

    Returns:
        List of control failure messages; empty when the control fires as expected.
    """
    with tempfile.TemporaryDirectory(prefix="transect-firth-tach-control-") as raw_tmp:
        tmp = Path(raw_tmp).resolve()
        stage_errors = _stage_throwaway_copy(repo_root, tmp)
        if stage_errors:
            return stage_errors
        mutate_error = mutate(tmp)
        if mutate_error is not None:
            return [mutate_error]
        return verify(tmp)


def _matches_core_to_entrypoint_violation(
    file_path: str,
    variant: str,
    payload: object,
) -> bool:
    """Return whether a JSON error entry is a core -> entrypoint `LayerViolation` on `__init__.py`.

    Returns:
        `True` if the entry matches the expected layer violation.
    """
    if (
        not file_path.endswith("src/transect_firth/__init__.py")
        or variant != "LayerViolation"
        or not isinstance(payload, dict)
    ):
        return False
    expected = {
        "usage_module": "transect_firth",
        "usage_layer": "core",
        "definition_module": "transect_firth.cli",
        "definition_layer": "entrypoint",
    }
    return all(payload.get(key) == value for key, value in expected.items())


def _verify_layer_violation_control(
    tach_bin: str,
    tmp: Path,
    label: str,
) -> list[str]:
    """Assert `tach check --output json` exits 1 with a core -> entrypoint `LayerViolation`.

    Returns:
        List of failure messages; empty if the expected `LayerViolation` fired.
    """
    rc, entries, combined = _run_tach_check_json(tach_bin, tmp)
    if rc != 1:
        return [f"boundaries: {label} expected tach check exit 1, got {rc}: {combined}"]
    if any(starmap(_matches_core_to_entrypoint_violation, _extract_code_errors(entries))):
        return []
    return [
        f"boundaries: {label} did not report LayerViolation from core to entrypoint: {combined}",
    ]


def _control_core_imports_entrypoint(tach_bin: str, repo_root: Path) -> list[str]:
    """Prove `transect_firth/__init__.py` importing `transect_firth.cli` fails `tach check`.

    Returns:
        List of failure messages; empty when the positive control fires.
    """

    def mutate(tmp: Path) -> str | None:
        init_file = tmp / "src" / "transect_firth" / "__init__.py"
        if not init_file.is_file():
            return "boundaries: missing src/transect_firth/__init__.py for LayerViolation control"
        _append_source(init_file, "import transect_firth.cli\n")
        return None

    return _run_control_in_throwaway(
        repo_root,
        mutate,
        lambda tmp: _verify_layer_violation_control(tach_bin, tmp, "core->entrypoint control"),
    )


def _control_type_checking_import(tach_bin: str, repo_root: Path) -> list[str]:
    """Prove `if TYPE_CHECKING:` core -> entrypoint import still fails `tach check`.

    Returns:
        List of failure messages; empty when the positive control fires.
    """

    def mutate(tmp: Path) -> str | None:
        init_file = tmp / "src" / "transect_firth" / "__init__.py"
        if not init_file.is_file():
            return "boundaries: missing src/transect_firth/__init__.py for TYPE_CHECKING control"
        _append_source(
            init_file,
            "from typing import TYPE_CHECKING\n\n"
            "if TYPE_CHECKING:\n"
            "    import transect_firth.cli\n",
        )
        return None

    return _run_control_in_throwaway(
        repo_root,
        mutate,
        lambda tmp: _verify_layer_violation_control(
            tach_bin,
            tmp,
            "TYPE_CHECKING core->entrypoint control",
        ),
    )


def _control_main_direct_core_import(tach_bin: str, repo_root: Path) -> list[str]:
    """Prove `transect_firth/__main__.py` importing `transect_firth` directly fails `tach check`.

    Returns:
        List of failure messages; empty when the positive control fires.
    """

    def mutate(tmp: Path) -> str | None:
        main_file = tmp / "src" / "transect_firth" / "__main__.py"
        if not main_file.is_file():
            return "boundaries: missing src/transect_firth/__main__.py for __main__ control"
        _append_source(main_file, "from transect_firth import __version__\n")
        return None

    def verify(tmp: Path) -> list[str]:
        rc, entries, combined = _run_tach_check_json(tach_bin, tmp)
        if rc != 1:
            msg = f"boundaries: __main__ isolation control expected exit 1, got {rc}: {combined}"
            return [msg]
        matched = any(
            file_path.endswith("src/transect_firth/__main__.py")
            and variant == "UndeclaredDependency"
            and isinstance(payload, dict)
            and payload.get("usage_module") == "transect_firth.__main__"
            and payload.get("definition_module") == "transect_firth"
            for file_path, variant, payload in _extract_code_errors(entries)
        )
        if not matched:
            msg = (
                "boundaries: __main__ isolation control did not report UndeclaredDependency "
                f"from transect_firth.__main__ to transect_firth: {combined}"
            )
            return [msg]
        return []

    return _run_control_in_throwaway(repo_root, mutate, verify)


def _control_undeclared_external_and_src_coverage(tach_bin: str, repo_root: Path) -> list[str]:
    """Prove every `.py` file under `src/` fails `tach check-external` on an undeclared import.

    Injecting `import requests` into every Python file under `src/` in one throwaway copy
    simultaneously proves `tach check-external` catches undeclared third-party imports AND
    that no over-broad `exclude` rule hides any module under `src/`.

    Returns:
        List of failure messages; empty when every `src/` `.py` file fires as expected.
    """
    expected_rel_paths: list[str] = []

    def mutate(tmp: Path) -> str | None:
        src_py_files = sorted(path for path in (tmp / "src").rglob("*.py") if path.is_file())
        if not src_py_files:
            return "boundaries: no Python files found under src/ for check-external control"
        for py_file in src_py_files:
            _append_source(py_file, f"import {UNDECLARED_EXTERNAL_PROBE}\n")
            expected_rel_paths.append(py_file.relative_to(tmp).as_posix())
        return None

    def verify(tmp: Path) -> list[str]:
        proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved tach executable, fixed args, throwaway temp dir outside worktree
            [tach_bin, "check-external"],
            cwd=tmp,
            env=_tach_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        combined = (proc.stdout + proc.stderr).replace("\\", "/").strip()
        expected_dep = f"Dependency '{UNDECLARED_EXTERNAL_PROBE}' is not declared"
        if proc.returncode != 1 or expected_dep not in combined:
            msg = (
                "boundaries: check-external positive control did not reject undeclared "
                f"'{UNDECLARED_EXTERNAL_PROBE}' with exit 1 (got {proc.returncode}): {combined}"
            )
            return [msg]

        errors: list[str] = []
        for rel_path in expected_rel_paths:
            pattern = re.compile(
                rf"\[FAIL\]\s+{re.escape(rel_path)}:\d+:\s+{re.escape(expected_dep)}",
            )
            if pattern.search(combined) is None:
                errors.append(
                    f"boundaries: check-external did not cover {rel_path} "
                    f"(possible over-broad exclude in tach.toml): {combined}",
                )
        return errors

    return _run_control_in_throwaway(repo_root, mutate, verify)


def _control_ignore_directive_variant(
    tach_bin: str,
    repo_root: Path,
    snippet: str,
    expected_variant: str,
) -> list[str]:
    """Prove an invalid `# tach-ignore` directive reports `expected_variant` in `tach check`.

    Returns:
        List of failure messages; empty when the positive control fires.
    """

    def mutate(tmp: Path) -> str | None:
        init_file = tmp / "src" / "transect_firth" / "__init__.py"
        if not init_file.is_file():
            return f"boundaries: missing src/transect_firth/__init__.py for {expected_variant}"
        _append_source(init_file, snippet)
        return None

    def verify(tmp: Path) -> list[str]:
        rc, entries, combined = _run_tach_check_json(tach_bin, tmp)
        if rc != 1:
            msg = (
                f"boundaries: {expected_variant} control expected tach check exit 1, "
                f"got {rc}: {combined}"
            )
            return [msg]
        matched = any(
            file_path.endswith("src/transect_firth/__init__.py") and variant == expected_variant
            for file_path, variant, _payload in _extract_code_errors(entries)
        )
        if not matched:
            msg = (
                f"boundaries: {expected_variant} control did not report "
                f"{expected_variant}: {combined}"
            )
            return [msg]
        return []

    return _run_control_in_throwaway(repo_root, mutate, verify)


def _control_interface_enforcement(tach_bin: str, repo_root: Path) -> list[str]:
    """Prove `cli.py` importing an unexposed core symbol fails `tach check` (`PrivateDependency`).

    Returns:
        List of failure messages; empty when the positive control fires.
    """

    def mutate(tmp: Path) -> str | None:
        init_file = tmp / "src" / "transect_firth" / "__init__.py"
        cli_file = tmp / "src" / "transect_firth" / "cli.py"
        if not init_file.is_file() or not cli_file.is_file():
            return "boundaries: missing package files for PrivateDependency interface control"
        _append_source(init_file, f"{PRIVATE_SYMBOL_PROBE}: int = 0\n")
        _append_source(cli_file, f"from transect_firth import {PRIVATE_SYMBOL_PROBE}\n")
        return None

    def verify(tmp: Path) -> list[str]:
        rc, entries, combined = _run_tach_check_json(tach_bin, tmp)
        if rc != 1:
            msg = (
                f"boundaries: PrivateDependency control expected tach check exit 1, "
                f"got {rc}: {combined}"
            )
            return [msg]
        expected_dep = f"transect_firth.{PRIVATE_SYMBOL_PROBE}"
        matched = any(
            file_path.endswith("src/transect_firth/cli.py")
            and variant == "PrivateDependency"
            and isinstance(payload, dict)
            and payload.get("dependency") == expected_dep
            for file_path, variant, payload in _extract_code_errors(entries)
        )
        if not matched:
            msg = (
                f"boundaries: PrivateDependency control did not reject unexposed "
                f"{expected_dep}: {combined}"
            )
            return [msg]
        return []

    return _run_control_in_throwaway(repo_root, mutate, verify)


def _resolve_package_source_roots(resolved_root: Path) -> list[Path]:
    """Return existing in-repo package source root directories (always including `src/`).

    Returns:
        Deduplicated list of existing source root directories under `resolved_root`.
    """
    candidates: list[str] = ["src"]
    _errors, tach_data = _load_toml_file(resolved_root / "tach.toml", "tach.toml")
    if tach_data is not None:
        raw_roots = tach_data.get("source_roots")
        if isinstance(raw_roots, list):
            for item in raw_roots:
                if not isinstance(item, str):
                    continue
                norm = _normalize_source_root(item)
                if norm not in {".", "", "/"} and not norm.startswith(".."):
                    candidates.append(norm)

    roots: list[Path] = []
    seen: set[Path] = set()
    for rel in candidates:
        candidate = (resolved_root / rel).resolve()
        if candidate in seen or not candidate.is_dir():
            continue
        try:
            candidate.relative_to(resolved_root)
        except ValueError:
            continue
        seen.add(candidate)
        roots.append(candidate)
    return roots


def _check_pyi_stubs(resolved_root: Path, source_roots: list[Path]) -> list[str]:
    """Reject `.pyi` stub files under package source roots because `tach` scans only `.py`.

    Returns:
        List of violation messages; empty when no `.pyi` files exist under source roots.
    """
    errors: list[str] = []
    for src_root in source_roots:
        for path in _walk_repo_files(src_root):
            if path.suffix.lower() == ".pyi":
                rel = path.relative_to(resolved_root).as_posix()
                errors.append(
                    f"boundaries: .pyi stub file {rel} under package source is forbidden "
                    "(tach scans only .py files)",
                )
    return errors


def _check_import_stmt(node: ast.Import, rel_path: str) -> list[str]:
    """Reject dynamic module loading imports in an `ast.Import` statement.

    Returns:
        List of violation messages for forbidden dynamic-loading imports.
    """
    errors: list[str] = []
    for alias in node.names:
        name = alias.name
        top = name.split(".", 1)[0]
        if name == "importlib":
            errors.append(
                f"boundaries: {rel_path}:{node.lineno}: dynamic module loading via "
                "`import importlib` is forbidden in package source "
                "(only importlib.metadata and importlib.resources are permitted)",
            )
        elif name.startswith("importlib."):
            submod = name.split(".", 2)[1]
            if submod not in _ALLOWED_IMPORTLIB_SUBMODULES:
                errors.append(
                    f"boundaries: {rel_path}:{node.lineno}: dynamic module loading via "
                    f"`import {name}` is forbidden in package source",
                )
        elif top in _FORBIDDEN_DYNAMIC_MODULES:
            errors.append(
                f"boundaries: {rel_path}:{node.lineno}: dynamic module loading via "
                f"`import {name}` is forbidden in package source",
            )
    return errors


def _check_import_from_stmt(node: ast.ImportFrom, rel_path: str) -> list[str]:
    """Reject dynamic module loading imports in an `ast.ImportFrom` statement.

    Returns:
        List of violation messages for forbidden dynamic-loading `from ... import` statements.
    """
    mod = node.module or ""
    if not mod:
        return []
    top = mod.split(".", 1)[0]
    errors: list[str] = []

    if mod == "importlib":
        errors.extend(
            f"boundaries: {rel_path}:{node.lineno}: dynamic module loading via "
            f"`from importlib import {alias.name}` is forbidden in package source"
            for alias in node.names
            if alias.name not in _ALLOWED_IMPORTLIB_SUBMODULES
        )
    elif mod.startswith("importlib."):
        submod = mod.split(".", 2)[1]
        if submod not in _ALLOWED_IMPORTLIB_SUBMODULES:
            errors.append(
                f"boundaries: {rel_path}:{node.lineno}: dynamic module loading via "
                f"`from {mod} import ...` is forbidden in package source",
            )
    elif top in _FORBIDDEN_DYNAMIC_MODULES:
        errors.append(
            f"boundaries: {rel_path}:{node.lineno}: dynamic module loading via "
            f"`from {mod} import ...` is forbidden in package source",
        )
    elif mod == "builtins":
        errors.extend(
            f"boundaries: {rel_path}:{node.lineno}: dynamic module loading via "
            f"`from builtins import {alias.name}` is forbidden in package source"
            for alias in node.names
            if alias.name in {"__import__", "*"}
        )
    elif mod == "pkgutil":
        errors.extend(
            f"boundaries: {rel_path}:{node.lineno}: dynamic module loading via "
            f"`from pkgutil import {alias.name}` is forbidden in package source"
            for alias in node.names
            if alias.name in {"resolve_name", "*"}
        )
    return errors


def _is_getattr_target(func: ast.expr) -> bool:
    """Return whether `func` refers to `getattr`.

    Returns:
        `True` if `func` is `getattr` or `*.getattr`.
    """
    return (isinstance(func, ast.Name) and func.id == "getattr") or (
        isinstance(func, ast.Attribute) and func.attr == "getattr"
    )


def _getattr_forbidden_attr(node: ast.AST) -> str | None:
    """Return the forbidden attribute name if `node` is `getattr(..., '<forbidden>')`.

    Returns:
        Forbidden attribute string, or `None` if `node` is not a matching `getattr` call.
    """
    if not isinstance(node, ast.Call) or not _is_getattr_target(node.func):
        return None
    if len(node.args) < _GETATTR_MIN_ARGS:
        return None
    attr_arg = node.args[1]
    if isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str):
        return attr_arg.value if attr_arg.value in _FORBIDDEN_DYNAMIC_ATTRS else None
    return None


def _check_dynamic_call_or_access(node: ast.AST, rel_path: str) -> list[str]:
    """Reject `__import__` references, dynamic-loader attributes, and `getattr` lookups.

    Returns:
        List of violation messages for this AST node.
    """
    lineno = getattr(node, "lineno", 1)
    if isinstance(node, ast.Name) and node.id == "__import__":
        msg = (
            f"boundaries: {rel_path}:{lineno}: dynamic module loading via "
            "`__import__` is forbidden in package source"
        )
        return [msg]
    if isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_DYNAMIC_ATTRS:
        msg = (
            f"boundaries: {rel_path}:{lineno}: dynamic module loading via "
            f"`.{node.attr}` is forbidden in package source"
        )
        return [msg]
    getattr_name = _getattr_forbidden_attr(node)
    if getattr_name is not None:
        msg = (
            f"boundaries: {rel_path}:{lineno}: dynamic module loading via "
            f"`getattr(..., {getattr_name!r})` is forbidden in package source"
        )
        return [msg]
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == "__import__"
    ):
        msg = (
            f"boundaries: {rel_path}:{lineno}: dynamic module loading via "
            "`['__import__']` lookup is forbidden in package source"
        )
        return [msg]
    return []


def _check_dynamic_imports_in_file(source: str, rel_path: str) -> list[str]:
    """Parse one package `.py` source string and reject dynamic module loading.

    Returns:
        List of violation messages; empty when clean.
    """
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        return [f"boundaries: {rel_path}:{exc.lineno or 1}: failed to parse Python source: {exc}"]

    errors: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            errors.extend(_check_import_stmt(node, rel_path))
        elif isinstance(node, ast.ImportFrom):
            errors.extend(_check_import_from_stmt(node, rel_path))
        else:
            errors.extend(_check_dynamic_call_or_access(node, rel_path))
    return errors


def _has_visible_reason(reason: str | None) -> bool:
    """Return whether a `# tach-ignore(...)` reason has at least one visible character.

    Returns:
        `True` when `reason` is non-None and contains a non-whitespace, non-control/format char.
    """
    if reason is None:
        return False
    return any(not (ch.isspace() or unicodedata.category(ch) in {"Cf", "Cc"}) for ch in reason)


def _check_tach_ignore_reasons_in_file(source: str, rel_path: str) -> list[str]:
    """Reject `# tach-ignore` comments whose reason is missing, whitespace-only, or invisible.

    Returns:
        List of violation messages; empty when every `# tach-ignore` comment carries a visible
        reason.
    """
    errors: list[str] = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, IndentationError) as exc:
        return [f"boundaries: {rel_path}: failed to tokenize comments: {exc}"]

    for tok in tokens:
        if tok.type != tokenize.COMMENT:
            continue
        errors.extend(
            f"boundaries: {rel_path}:{tok.start[0]}: # tach-ignore directive must "
            "carry a non-blank reason"
            for match in _TACH_IGNORE_DIRECTIVE_RE.finditer(tok.string)
            if not _has_visible_reason(match.group("reason"))
        )
    return errors


def check_package_source_guards(repo_root: Path) -> list[str]:
    """Enforce package-source boundary guards that `tach 0.35.3` alone cannot cover.

    Checks all files under package source roots (`src/`):
    - Rejects `.pyi` stub files (`tach` scans only `.py`).
    - Rejects dynamic module loading (`importlib.import_module`, `__import__`,
        `importlib.util` spec loading, `runpy`, etc.) while permitting `importlib.metadata` and
        `importlib.resources`.
    - Rejects missing, whitespace-only, or invisible `# tach-ignore` reasons (such as
        `# tach-ignore( )`), which `tach 0.35.3` otherwise accepts.

    Returns:
        List of violation messages; empty when clean.
    """
    resolved_root = repo_root.resolve()
    source_roots = _resolve_package_source_roots(resolved_root)
    errors = _check_pyi_stubs(resolved_root, source_roots)

    for src_root in source_roots:
        for path in _walk_repo_files(src_root):
            if path.suffix.lower() != ".py":
                continue
            rel = path.relative_to(resolved_root).as_posix()
            try:
                source = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                errors.append(f"boundaries: failed to read {rel}: {exc}")
                continue
            errors.extend(_check_dynamic_imports_in_file(source, rel))
            errors.extend(_check_tach_ignore_reasons_in_file(source, rel))
    return errors


def _control_pyi_stub_rejected(repo_root: Path) -> list[str]:
    """Prove a `.pyi` stub under `src/` is rejected by `check_package_source_guards`.

    Returns:
        List of failure messages; empty when the positive control fires.
    """
    stub_rel = "src/transect_firth/_tach_stub_control.pyi"

    def mutate(tmp: Path) -> str | None:
        stub = tmp / stub_rel
        stub.write_text(
            "import anyio\nfrom transect_firth.cli import build_parser\n",
            encoding="utf-8",
        )
        return None

    def verify(tmp: Path) -> list[str]:
        guard_errors = check_package_source_guards(tmp)
        if not any(".pyi" in err.lower() and stub_rel in err for err in guard_errors):
            msg = (
                f"boundaries: .pyi stub positive control did not reject {stub_rel}: "
                f"{guard_errors!r}"
            )
            return [msg]
        return []

    return _run_control_in_throwaway(repo_root, mutate, verify)


def _control_dynamic_module_loading_rejected(repo_root: Path) -> list[str]:
    """Prove dynamic module loading in `src/` fails `check_package_source_guards`.

    Returns:
        List of failure messages; empty when all three dynamic-load probes fire.
    """
    probes: tuple[tuple[str, str], ...] = (
        (
            "src/transect_firth/_dyn_import_module_probe.py",
            'import importlib\n\nMOD = importlib.import_module("anyio")\n',
        ),
        (
            "src/transect_firth/_dyn_dunder_import_probe.py",
            'MOD = __import__("anyio")\n',
        ),
        (
            "src/transect_firth/_dyn_spec_probe.py",
            (
                "import importlib.util\n\n"
                'SPEC = importlib.util.spec_from_file_location("x", "x.py")\n'
            ),
        ),
    )

    def mutate(tmp: Path) -> str | None:
        for rel, content in probes:
            (tmp / rel).write_text(content, encoding="utf-8")
        return None

    def verify(tmp: Path) -> list[str]:
        guard_errors = check_package_source_guards(tmp)
        return [
            f"boundaries: dynamic-loading positive control did not reject {rel}: {guard_errors!r}"
            for rel, _content in probes
            if not any(
                rel in err and "dynamic module loading" in err.lower() for err in guard_errors
            )
        ]

    return _run_control_in_throwaway(repo_root, mutate, verify)


def _control_whitespace_tach_ignore_rejected(repo_root: Path) -> list[str]:
    """Prove `# tach-ignore( )` on a real layer violation fails `check_package_source_guards`.

    Returns:
        List of failure messages; empty when the positive control fires.
    """

    def mutate(tmp: Path) -> str | None:
        init_file = tmp / "src" / "transect_firth" / "__init__.py"
        if not init_file.is_file():
            return "boundaries: missing src/transect_firth/__init__.py for whitespace ignore check"
        _append_source(
            init_file,
            "# tach-ignore( ) transect_firth.cli\nimport transect_firth.cli\n",
        )
        return None

    def verify(tmp: Path) -> list[str]:
        guard_errors = check_package_source_guards(tmp)
        if not any(
            "src/transect_firth/__init__.py" in err and "non-blank reason" in err.lower()
            for err in guard_errors
        ):
            msg = (
                "boundaries: whitespace-only # tach-ignore( ) positive control did not fire: "
                f"{guard_errors!r}"
            )
            return [msg]
        return []

    return _run_control_in_throwaway(repo_root, mutate, verify)


def check_boundary_positive_controls(tach_bin: str, repo_root: Path) -> list[str]:
    """Run all tach positive controls on throwaway copies without touching real `src/`.

    Returns:
        List of control failure messages; empty when every control fires as expected.
    """
    resolved_root = repo_root.resolve()
    return [
        *_control_core_imports_entrypoint(tach_bin, resolved_root),
        *_control_undeclared_external_and_src_coverage(tach_bin, resolved_root),
        *_control_type_checking_import(tach_bin, resolved_root),
        *_control_main_direct_core_import(tach_bin, resolved_root),
        *_control_ignore_directive_variant(
            tach_bin,
            resolved_root,
            "# tach-ignore transect_firth.cli\nimport transect_firth.cli\n",
            "MissingIgnoreDirectiveReason",
        ),
        *_control_ignore_directive_variant(
            tach_bin,
            resolved_root,
            "# tach-ignore(unused positive control) transect_firth.cli\n"
            "from transect_firth import __version__\n",
            "UnusedIgnoreDirective",
        ),
        *_control_interface_enforcement(tach_bin, resolved_root),
        *_control_pyi_stub_rejected(resolved_root),
        *_control_dynamic_module_loading_rejected(resolved_root),
        *_control_whitespace_tach_ignore_rejected(resolved_root),
    ]


def _run_live_tach_commands(tach_bin: str, target_root: Path) -> list[str]:
    """Run `tach check` and `tach check-external` on `target_root` and report failures.

    Returns:
        List of failure messages; empty when both commands exit 0.
    """
    errors: list[str] = []
    for subcmd in ("check", "check-external"):
        proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved tach executable, fixed subcommand, no shell
            [tach_bin, subcmd],
            cwd=target_root,
            env=_tach_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.stdout:
            sys.stdout.write(proc.stdout)
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        if proc.returncode != 0:
            errors.append(f"boundaries: `tach {subcmd}` failed with exit code {proc.returncode}")
    return errors


def _parse_stage_entry(entry: bytes) -> tuple[str, str, str, str] | None:
    """Parse one NUL-delimited `git ls-files -z --stage` entry.

    Returns:
        Tuple of `(mode, oid, stage, rel_path)`, or `None` if empty or malformed.
    """
    if not entry:
        return None
    meta_bytes, sep, path_bytes = entry.partition(b"\t")
    if not sep:
        return None
    parts = meta_bytes.decode("ascii", errors="replace").split()
    if len(parts) < _STAGE_META_MIN_FIELDS:
        return None
    return (parts[0], parts[1], parts[2], os.fsdecode(path_bytes))


def _write_staged_blob(
    git_bin: str,
    repo_root: Path,
    dest: Path,
    entry: tuple[str, str, str, str],
) -> str | None:
    """Write one stage-0 regular or symlink Git index blob into `dest`.

    Returns:
        Error message on read failure, or `None` on success.
    """
    mode, oid, _stage, rel_path = entry
    if mode not in _REGULAR_FILE_MODES and mode != _SYMLINK_MODE:
        return None
    cat_proc = _run_git(git_bin, repo_root, "cat-file", "blob", oid, preserve_repo_env=True)
    if cat_proc.returncode != 0:
        detail = cat_proc.stderr.decode("utf-8", errors="replace").strip()
        return f"boundaries: failed to read index blob {rel_path}: {detail}"
    target = dest / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    if mode == _SYMLINK_MODE:
        target.symlink_to(os.fsdecode(cat_proc.stdout))
    else:
        target.write_bytes(cat_proc.stdout)
    return None


def _materialize_staged_index_snapshot(git_bin: str, repo_root: Path, dest: Path) -> list[str]:
    """Materialize boundary-relevant blobs from the active Git index (`GIT_INDEX_FILE`).

    Returns:
        List of materialization or merge-conflict errors; empty on success.
    """
    stage_proc = _run_git(git_bin, repo_root, "ls-files", "-z", "--stage", preserve_repo_env=True)
    if stage_proc.returncode != 0:
        detail = stage_proc.stderr.decode("utf-8", errors="replace").strip()
        return [f"boundaries: failed to inspect active git index: {detail}"]

    errors: list[str] = []
    for raw_entry in stage_proc.stdout.split(b"\x00"):
        parsed = _parse_stage_entry(raw_entry)
        if parsed is None or not _is_boundary_relevant_path(parsed[3]):
            continue
        if parsed[2] != "0":
            errors.append(
                f"boundaries: unresolved merge-conflict stage {parsed[2]} for {parsed[3]}",
            )
            continue
        write_error = _write_staged_blob(git_bin, repo_root, dest, parsed)
        if write_error is not None:
            errors.append(write_error)
    return errors


def _materialize_tracked_snapshot(git_bin: str, repo_root: Path, dest: Path) -> list[str]:
    """Copy tracked boundary-relevant files from `repo_root` into `dest`, skipping untracked files.

    Returns:
        List of materialization errors; empty on success.
    """
    ls_proc = _run_git(git_bin, repo_root, "ls-files", "-z", "--cached", preserve_repo_env=True)
    if ls_proc.returncode != 0:
        detail = ls_proc.stderr.decode("utf-8", errors="replace").strip()
        return [f"boundaries: failed to list tracked files: {detail}"]

    for entry in ls_proc.stdout.split(b"\x00"):
        if not entry:
            continue
        rel_path = os.fsdecode(entry)
        if not _is_boundary_relevant_path(rel_path):
            continue
        src_path = repo_root / rel_path
        target = dest / rel_path
        if src_path.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(src_path.readlink())
        elif src_path.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, target)
    return []


def _run_all_checks_on_root(tach_bin: str, target_root: Path) -> list[str]:
    """Run config invariants, source guards, `tach check`, `tach check-external`, and controls.

    Returns:
        Combined list of failure messages; empty when every check passes.
    """
    errors = check_tach_config_invariants(target_root)
    errors.extend(check_package_source_guards(target_root))
    errors.extend(_run_live_tach_commands(tach_bin, target_root))
    errors.extend(check_boundary_positive_controls(tach_bin, target_root))
    return errors


def _resolve_scope(explicit_scope: str | None, *, explicit_repo_root: bool) -> str:
    """Resolve effective scope (`full`, `staged`, or `tracked`) from args and hook environment.

    Returns:
        One of `"full"`, `"staged"`, or `"tracked"`.
    """
    if explicit_scope is not None:
        return explicit_scope
    if explicit_repo_root:
        return "full"
    env_scope = os.environ.get(SCOPE_ENV_VAR, "").strip()
    if env_scope == "staged" or os.environ.get("GIT_INDEX_FILE"):
        return "staged"
    if env_scope == "tracked" or os.environ.get("PRE_COMMIT") == "1":
        return "tracked"
    return "full"


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run tach boundary checks, config invariants, and positive controls offline.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Optional repository root directory (defaults to this repository).",
    )
    parser.add_argument(
        "--scope",
        choices=("full", "staged", "tracked"),
        default=None,
        help="Input scope: full working tree, active git index (staged), or tracked files.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run tach checks, config invariants, and throwaway positive controls offline.

    Returns:
        0 if all checks pass, 1 on any violation, 2 if required tools are unavailable.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    repo_root = (args.repo_root or REPO_ROOT).resolve()
    scope = _resolve_scope(args.scope, explicit_repo_root=args.repo_root is not None)

    try:
        tach_bin = _require_tach()
        git_bin = _resolve_tool("git") if scope in {"staged", "tracked"} else ""
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    if scope == "full":
        errors = _run_all_checks_on_root(tach_bin, repo_root)
    else:
        with tempfile.TemporaryDirectory(prefix="transect-firth-tach-scope-") as raw_tmp:
            snapshot_root = Path(raw_tmp).resolve()
            mat_errors = (
                _materialize_staged_index_snapshot(git_bin, repo_root, snapshot_root)
                if scope == "staged"
                else _materialize_tracked_snapshot(git_bin, repo_root, snapshot_root)
            )
            errors = mat_errors or _run_all_checks_on_root(tach_bin, snapshot_root)

    if errors:
        for line in errors:
            sys.stderr.write(f"{line}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
