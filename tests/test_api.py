# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Public package surface, stdlib-only import, and metadata tests for transect_firth."""

import ast
import importlib.metadata
import json
import re
import sys
import tomllib
from pathlib import Path

import anyio
import pytest

# Run in a fresh isolated interpreter (`python -I`) so imports from the pytest
# process cannot pollute `sys.modules`. Only `sys` is imported before
# `transect_firth` so the delta reflects `import transect_firth` alone.
_IMPORT_PROBE = """
import sys

before = set(sys.modules)

import transect_firth

after_modules = dict(sys.modules)

import importlib.metadata
import json
from pathlib import Path

stdlib = set(sys.stdlib_module_names) | set(sys.builtin_module_names)

def is_non_stdlib(mod_name: str) -> bool:
    top = mod_name.partition(".")[0]
    if top in {"transect_firth", "__main__"}:
        return False
    mod = after_modules.get(mod_name)
    mod_file = getattr(mod, "__file__", None)
    file_in_site = mod_file is not None and "site-packages" in Path(mod_file).parts
    mod_path = getattr(mod, "__path__", None)
    path_in_site = mod_path is not None and any(
        "site-packages" in Path(entry).parts for entry in mod_path
    )
    return top not in stdlib or file_in_site or path_in_site

non_stdlib_added = [
    {"name": name, "file": getattr(after_modules.get(name), "__file__", None)}
    for name in sorted(set(after_modules) - before)
    if is_non_stdlib(name)
]

package_dir = Path(transect_firth.__file__).resolve().parent
print(json.dumps({
    "all": getattr(transect_firth, "__all__", None),
    "all_type": type(getattr(transect_firth, "__all__", None)).__name__,
    "version": getattr(transect_firth, "__version__", None),
    "metadata_version": importlib.metadata.version("transect-firth"),
    "has_py_typed": (package_dir / "py.typed").is_file(),
    "non_stdlib_added": non_stdlib_added,
    "modules": sorted(after_modules),
}))
"""

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_PACKAGE_DIR = REPO_ROOT / "src" / "transect_firth"
DEV_ONLY_TOP_LEVEL = frozenset({"anyio", "mypy", "pytest", "ruff", "trio"})


async def _run_import_probe() -> dict[str, object]:
    """Run the import probe in a fresh isolated Python interpreter via anyio.

    Returns:
        Decoded JSON report from the isolated interpreter.
    """
    result = await anyio.run_process(
        [sys.executable, "-I", "-c", _IMPORT_PROBE],
        check=False,
    )
    stderr = result.stderr.decode("utf-8", errors="replace")
    assert result.returncode == 0, stderr
    report: dict[str, object] = json.loads(result.stdout.decode("utf-8"))
    return report


@pytest.mark.anyio
async def test_import_loads_only_standard_library() -> None:
    """`import transect_firth` in a fresh interpreter loads nothing outside the stdlib."""
    report = await _run_import_probe()

    assert report["non_stdlib_added"] == []
    modules = report["modules"]
    assert isinstance(modules, list)
    assert "transect_firth.cli" not in modules
    dev_loaded = sorted(
        name for name in modules if str(name).partition(".")[0] in DEV_ONLY_TOP_LEVEL
    )
    assert dev_loaded == []


@pytest.mark.anyio
async def test_public_api_version_and_py_typed() -> None:
    """The package exports `__version__` matching metadata and ships `py.typed`."""
    report = await _run_import_probe()

    expected = importlib.metadata.version("transect-firth")
    assert report["all"] == ["__version__"]
    assert report["all_type"] == "list"
    assert report["version"] == report["metadata_version"]
    assert report["version"] == expected
    assert report["has_py_typed"] is True


def test_package_metadata_license_and_python_versions() -> None:
    """Distribution metadata declares Apache-2.0, Steven Cutting, >=3.14, and no runtime deps."""
    metadata = importlib.metadata.metadata("transect-firth")
    assert metadata["License-Expression"] == "Apache-2.0"
    assert metadata["Requires-Python"] == ">=3.14"
    author = metadata["Author"]
    assert author == "Steven Cutting"
    assert not importlib.metadata.requires("transect-firth")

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
    assert pyproject["project"]["dependencies"] == []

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
