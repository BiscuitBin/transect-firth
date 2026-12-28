# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Public package surface, stdlib-only import, and metadata tests for transect_firth."""

import ast
import importlib.metadata
import json
import re
import sys
import sysconfig
import tomllib
from pathlib import Path

import anyio
import pytest

import transect_firth

# Run in a fresh isolated interpreter with site disabled (`python -I -S`) so no
# `.pth` files or startup hooks can preload third-party modules before the target
# import runs. Only stdlib paths plus the explicitly staged target path are on
# `sys.path`.
_IMPORT_PROBE = """
import importlib
import sys

sys.path = [p for p in sys.path if "site-packages" not in p]
sys.path.insert(0, sys.argv[1])
for extra_path in sys.argv[3:]:
    sys.path.append(extra_path)

target_name = sys.argv[2]
target_mod = importlib.import_module(target_name)
after_modules = dict(sys.modules)

import importlib.metadata
import json
from pathlib import Path

stdlib = set(sys.stdlib_module_names) | set(sys.builtin_module_names)
allowed_roots = {target_name.partition(".")[0], "__main__"}

def is_non_stdlib(mod_name: str) -> bool:
    top = mod_name.partition(".")[0]
    if top in allowed_roots:
        return False
    mod = after_modules.get(mod_name)
    mod_file = getattr(mod, "__file__", None)
    file_in_site = mod_file is not None and "site-packages" in Path(mod_file).parts
    mod_path = getattr(mod, "__path__", None)
    path_in_site = mod_path is not None and any(
        "site-packages" in Path(entry).parts for entry in mod_path
    )
    return top not in stdlib or file_in_site or path_in_site

non_stdlib = [
    {"name": name, "file": getattr(after_modules.get(name), "__file__", None)}
    for name in sorted(after_modules)
    if is_non_stdlib(name)
]

target_file = getattr(target_mod, "__file__", None)
package_dir = Path(target_file).resolve().parent if target_file is not None else None
has_py_typed = package_dir is not None and (package_dir / "py.typed").is_file()
metadata_version = (
    importlib.metadata.version("transect-firth")
    if target_name == "transect_firth"
    else None
)
print(json.dumps({
    "all": getattr(target_mod, "__all__", None),
    "all_type": type(getattr(target_mod, "__all__", None)).__name__,
    "version": getattr(target_mod, "__version__", None),
    "metadata_version": metadata_version,
    "has_py_typed": has_py_typed,
    "non_stdlib": non_stdlib,
    "modules": sorted(after_modules),
}))
"""

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_PACKAGE_DIR = REPO_ROOT / "src" / "transect_firth"
DEV_ONLY_TOP_LEVEL = frozenset({"anyio", "mypy", "pytest", "ruff", "trio"})


def _stage_isolated_package_root(tmp_path: Path) -> Path:
    """Create a directory containing only `transect_firth` and its `.dist-info` metadata.

    Returns:
        Path to the staged directory suitable for `sys.path` under `python -I -S`.
    """
    pkg_file = transect_firth.__file__
    assert pkg_file is not None
    pkg_dir = Path(pkg_file).resolve().parent

    dist = importlib.metadata.distribution("transect-firth")
    metadata_rel = next(
        (
            entry
            for entry in (dist.files or ())
            if entry.name == "METADATA" and entry.parent.name.endswith(".dist-info")
        ),
        None,
    )
    assert metadata_rel is not None, "could not locate transect-firth .dist-info/METADATA"
    dist_info_dir = Path(str(dist.locate_file(metadata_rel))).resolve().parent

    isolated = tmp_path / "isolated_pkg"
    isolated.mkdir(parents=True, exist_ok=True)
    pkg_link = isolated / "transect_firth"
    if not pkg_link.exists():
        pkg_link.symlink_to(pkg_dir)
    dist_link = isolated / dist_info_dir.name
    if not dist_link.exists():
        dist_link.symlink_to(dist_info_dir)
    return isolated


async def _run_isolated_import_probe(
    search_root: Path,
    target_name: str,
    *extra_paths: Path,
) -> tuple[int, dict[str, object] | None, str]:
    """Run `_IMPORT_PROBE` under `python -I -S` via anyio.

    Returns:
        Tuple of `(returncode, decoded_report_or_none, stderr)`.
    """
    result = await anyio.run_process(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            _IMPORT_PROBE,
            str(search_root),
            target_name,
            *(str(path) for path in extra_paths),
        ],
        check=False,
    )
    stdout = result.stdout.decode("utf-8", errors="replace")
    stderr = result.stderr.decode("utf-8", errors="replace")
    report: dict[str, object] | None = json.loads(stdout) if result.returncode == 0 else None
    return (result.returncode, report, stderr)


def _dev_site_packages() -> tuple[Path, ...]:
    """Return deduplicated `purelib`/`platlib` paths for the active dev environment.

    Returns:
        Tuple of existing site-packages paths for the active interpreter.
    """
    candidates = [
        Path(path).resolve()
        for scheme_key in ("purelib", "platlib")
        if (path := sysconfig.get_path(scheme_key))
    ]
    return tuple(dict.fromkeys(candidates))


def _assert_stdlib_only_report(report: dict[str, object] | None) -> None:
    """Assert that a `-I -S` probe report contains no site module and no third-party imports."""
    assert report is not None
    assert report["non_stdlib"] == []
    modules = report["modules"]
    assert isinstance(modules, list)
    assert "site" not in modules
    assert "transect_firth.cli" not in modules
    dev_loaded = sorted(
        name for name in modules if str(name).partition(".")[0] in DEV_ONLY_TOP_LEVEL
    )
    assert dev_loaded == []


@pytest.mark.anyio
async def test_import_loads_only_standard_library(tmp_path: Path) -> None:
    """`import transect_firth` under `python -I -S` loads only stdlib, with or without dev site."""
    isolated_root = _stage_isolated_package_root(tmp_path)

    # Run 1: strictly isolated (no site-packages on sys.path).
    isolated_rc, isolated_report, isolated_err = await _run_isolated_import_probe(
        isolated_root,
        "transect_firth",
    )
    assert isolated_rc == 0, isolated_err
    _assert_stdlib_only_report(isolated_report)

    # Run 2: `-I -S` with dev site-packages appended so conditional `try: import <dep>` blocks
    # would resolve if present, while site/.pth startup hooks stay disabled.
    dev_rc, dev_report, dev_err = await _run_isolated_import_probe(
        isolated_root,
        "transect_firth",
        *_dev_site_packages(),
    )
    assert dev_rc == 0, dev_err
    _assert_stdlib_only_report(dev_report)


def _flagged_third_party_names(report: dict[str, object] | None) -> set[str]:
    """Extract flagged non-stdlib module names from a `-I -S` probe report.

    Returns:
        Set of non-stdlib module names recorded by the probe.
    """
    assert report is not None
    modules = report["modules"]
    assert isinstance(modules, list)
    assert "site" not in modules
    non_stdlib = report["non_stdlib"]
    assert isinstance(non_stdlib, list)
    return {
        str(entry["name"]) for entry in non_stdlib if isinstance(entry, dict) and "name" in entry
    }


@pytest.mark.anyio
async def test_import_probe_fails_when_module_imports_third_party(tmp_path: Path) -> None:
    """Negative control: `-I -S` probes catch an unconditional third-party import."""
    probe_dir = tmp_path / "bad_pkg_root"
    await anyio.Path(probe_dir).mkdir()
    await anyio.Path(probe_dir / "bad_dep.py").write_text("import anyio\n", encoding="utf-8")

    # Without site-packages, importing a third-party dependency fails immediately.
    isolated_rc, isolated_report, isolated_err = await _run_isolated_import_probe(
        probe_dir,
        "bad_dep",
    )
    assert isolated_rc != 0
    assert isolated_report is None
    assert "ModuleNotFoundError" in isolated_err
    assert "anyio" in isolated_err

    # With dev site-packages appended under `-I -S`, the full sys.modules audit flags anyio.
    exposed_rc, exposed_report, exposed_err = await _run_isolated_import_probe(
        probe_dir,
        "bad_dep",
        *_dev_site_packages(),
    )
    assert exposed_rc == 0, exposed_err
    assert "anyio" in _flagged_third_party_names(exposed_report)


@pytest.mark.anyio
async def test_import_probe_catches_conditional_third_party_import(tmp_path: Path) -> None:
    """Negative control: Run 2 catches `try: import anyio except ImportError`."""
    probe_dir = tmp_path / "cond_pkg_root"
    await anyio.Path(probe_dir).mkdir()
    await anyio.Path(probe_dir / "conditional_dep.py").write_text(
        "try:\n    import anyio\nexcept ImportError:\n    anyio = None\n",
        encoding="utf-8",
    )

    # Run 1 (no site-packages) hits `except ImportError` and reports nothing non-stdlib.
    iso_rc, iso_report, iso_err = await _run_isolated_import_probe(probe_dir, "conditional_dep")
    assert iso_rc == 0, iso_err
    assert not _flagged_third_party_names(iso_report)

    # Run 2 (dev site-packages appended under `-I -S`) resolves `anyio` and flags it.
    dev_rc, dev_report, dev_err = await _run_isolated_import_probe(
        probe_dir,
        "conditional_dep",
        *_dev_site_packages(),
    )
    assert dev_rc == 0, dev_err
    assert "anyio" in _flagged_third_party_names(dev_report)


@pytest.mark.anyio
async def test_public_api_version_and_py_typed(tmp_path: Path) -> None:
    """The package exports `__version__` matching metadata and ships `py.typed`."""
    isolated_root = _stage_isolated_package_root(tmp_path)
    rc, report, stderr = await _run_isolated_import_probe(isolated_root, "transect_firth")

    assert rc == 0, stderr
    assert report is not None
    expected = importlib.metadata.version("transect-firth")
    assert report["all"] == ["__version__"]
    assert report["all_type"] == "list"
    assert report["version"] == report["metadata_version"]
    assert report["version"] == expected
    assert report["has_py_typed"] is True


def test_package_metadata_license_and_python_versions() -> None:
    """Distribution metadata declares Apache-2.0, Steven Cutting, >=3.14, and ranged deps."""
    metadata = importlib.metadata.metadata("transect-firth")
    assert metadata["License-Expression"] == "Apache-2.0"
    assert metadata["Requires-Python"] == ">=3.14"
    author = metadata["Author"]
    assert author == "Steven Cutting"

    assert (REPO_ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.15"

    license_path = REPO_ROOT / "LICENSE"
    assert license_path.is_file()
    license_text = license_path.read_text(encoding="utf-8")
    assert "Apache License" in license_text
    assert "Version 2.0, January 2004" in license_text
    assert re.search(
        rf"^   Copyright \d{{4}}(?:-\d{{4}})? {re.escape(author)}$",
        license_text,
        re.MULTILINE,
    ), "LICENSE does not name the package Author as copyright holder"

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["authors"] == [{"name": author}]
    dependencies = pyproject["project"]["dependencies"]
    assert all(re.search(r">=[^,]+,<[^,]+$", dependency) for dependency in dependencies)
    names = {re.split(r"[\[<>=]", dependency, maxsplit=1)[0] for dependency in dependencies}
    assert names == {"anycorn", "anyio", "duckdb", "fastapi", "starlette", "typer"}
    assert len(importlib.metadata.requires("transect-firth") or []) == len(dependencies)
    required_uv = pyproject["tool"]["uv"]["required-version"]
    assert isinstance(required_uv, str)
    assert re.fullmatch(r"==\d+\.\d+\.\d+", required_uv), required_uv

    ruff_cfg = tomllib.loads((REPO_ROOT / "ruff.toml").read_text(encoding="utf-8"))
    notice_rgx = ruff_cfg["lint"]["flake8-copyright"]["notice-rgx"]
    compiled = re.compile(notice_rgx)
    assert compiled.match(f"# Copyright 2026 {author}\n# SPDX-License-Identifier: Apache-2.0\n")
    assert not compiled.match(
        "# Copyright 2026 Different Holder\n# SPDX-License-Identifier: Apache-2.0\n"
    )


def test_version_literal_is_not_duplicated_in_source() -> None:
    """No Python module under `src/transect_firth` duplicates the version literal."""
    metadata_version = importlib.metadata.version("transect-firth")
    for path in sorted(SRC_PACKAGE_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value == metadata_version:
                pytest.fail(f"{path} duplicates version literal {metadata_version!r}")
