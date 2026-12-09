# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Verify tach configuration invariants and run module-boundary positive controls."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from itertools import starmap
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
STRAY_TACH_CONFIGS: tuple[str, ...] = ("tach.yml", "tach.yaml")
UNDECLARED_EXTERNAL_PROBE = "requests"
PRIVATE_SYMBOL_PROBE = "_TACH_PRIVATE_BOUNDARY_PROBE"


def _require_tach() -> str:
    """Resolve the `tach` executable living beside the active Python interpreter.

    Returns:
        Absolute path to `tach`.

    Raises:
        RuntimeError: If `tach` cannot be found.
    """
    resolved = shutil.which("tach", path=str(Path(sys.executable).parent))
    if resolved is None:
        resolved = shutil.which("tach")
    if resolved is None:
        msg = "boundaries: tach executable not found"
        raise RuntimeError(msg)
    return str(Path(resolved).resolve())


def _tach_env() -> dict[str, str]:
    """Build a deterministic environment for running `tach` subprocesses.

    Returns:
        Copy of `os.environ` with `NO_COLOR=1`.
    """
    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    return env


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


def _check_layers_and_roots(data: dict[str, object]) -> list[str]:
    """Verify `source_roots`, strict flags, and `entrypoint` above `core` in `layers`.

    Returns:
        List of violation messages; empty when valid.
    """
    errors: list[str] = []

    source_roots = data.get("source_roots")
    if not isinstance(source_roots, list) or "src" not in source_roots:
        errors.append(
            f"boundaries: tach.toml source_roots must include 'src', got {source_roots!r}",
        )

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
    elif "entrypoint" not in layers or "core" not in layers:
        errors.append(
            "boundaries: tach.toml layers must declare both 'entrypoint' and 'core', "
            f"got {layers!r}",
        )
    elif layers.index("entrypoint") >= layers.index("core"):
        errors.append(
            "boundaries: tach.toml layers must place 'entrypoint' above 'core' "
            f"(highest first), got {layers!r}",
        )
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
    """Verify `tach.toml` keeps strict boundary, layer, and ignore-directive settings.

    Returns:
        List of configuration violation messages; empty when valid.
    """
    resolved_root = repo_root.resolve()
    errors: list[str] = [
        f"boundaries: stray tach configuration file {name} found alongside tach.toml"
        for name in STRAY_TACH_CONFIGS
        if (resolved_root / name).exists()
    ]

    tach_errors, tach_data = _load_toml_file(resolved_root / "tach.toml", "tach.toml")
    pyproject_errors, pyproject_data = _load_toml_file(
        resolved_root / "pyproject.toml",
        "pyproject.toml",
    )
    errors.extend(tach_errors)
    errors.extend(pyproject_errors)
    if tach_data is None:
        return errors

    errors.extend(_check_layers_and_roots(tach_data))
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


def _control_undeclared_external_import(tach_bin: str, repo_root: Path) -> list[str]:
    """Prove an undeclared third-party import fails `tach check-external`.

    Returns:
        List of failure messages; empty when the positive control fires.
    """

    def mutate(tmp: Path) -> str | None:
        init_file = tmp / "src" / "transect_firth" / "__init__.py"
        if not init_file.is_file():
            return "boundaries: missing src/transect_firth/__init__.py for check-external control"
        _append_source(init_file, f"import {UNDECLARED_EXTERNAL_PROBE}\n")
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
        combined = (proc.stdout + proc.stderr).strip()
        expected = f"Dependency '{UNDECLARED_EXTERNAL_PROBE}' is not declared"
        if proc.returncode != 1 or expected not in combined:
            msg = (
                "boundaries: check-external positive control did not reject undeclared "
                f"'{UNDECLARED_EXTERNAL_PROBE}' with exit 1 (got {proc.returncode}): {combined}"
            )
            return [msg]
        return []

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


def check_boundary_positive_controls(tach_bin: str, repo_root: Path) -> list[str]:
    """Run all tach positive controls on throwaway copies without touching real `src/`.

    Returns:
        List of control failure messages; empty when every control fires as expected.
    """
    resolved_root = repo_root.resolve()
    return [
        *_control_core_imports_entrypoint(tach_bin, resolved_root),
        *_control_undeclared_external_import(tach_bin, resolved_root),
        *_control_type_checking_import(tach_bin, resolved_root),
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
    ]


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify tach config invariants and run module-boundary positive controls.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run tach config guards and throwaway positive controls, exiting non-zero on failure.

    Returns:
        0 if all checks pass, 1 on any violation, 2 if `tach` is unavailable.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    repo_root: Path = args.repo_root.resolve()
    try:
        tach_bin = _require_tach()
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    errors = [
        *check_tach_config_invariants(repo_root),
        *check_boundary_positive_controls(tach_bin, repo_root),
    ]
    if errors:
        for line in errors:
            sys.stderr.write(f"{line}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
