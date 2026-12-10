# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Tests for coverage configuration, exclusions, floor enforcement, and subprocess tracking."""

import ast
import configparser
import json
import os
import re
import shutil
import sys
from pathlib import Path

import anyio
import pytest

from git_helpers import ProcessResult, isolated_git_env, run_git

REPO_ROOT = Path(__file__).resolve().parent.parent
COVERAGERC = REPO_ROOT / ".coveragerc"
SRC_DIR = REPO_ROOT / "src" / "transect_firth"
INIT_SOURCE = SRC_DIR / "__init__.py"
MAIN_SOURCE = SRC_DIR / "__main__.py"
CLI_SOURCE = SRC_DIR / "cli.py"
EXPECTED_FLOOR = 95
EXPECTED_PRECISION = 2
EXPECTED_EXCLUDE_COUNT = 4
COVERAGE_FLOOR_EXIT_CODE = 2
MIN_PARALLEL_FILES_WITH_SUBPROCESSES = 3
PRAGMA_COVER_LINE = 4
MAIN_IMPORT_LINE = 5

_BACKEND_CLASS_NAMES: dict[str, str] = {
    "asyncio": "AsyncIOBackend",
    "trio": "TrioBackend",
}


def _uv_bin() -> str:
    """Resolve the `uv` executable on PATH.

    Returns:
        Absolute path to `uv`.
    """
    uv = shutil.which("uv")
    assert uv is not None, "uv executable not found on PATH"
    return uv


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


def _base_python() -> str:
    """Return the base Python interpreter matching the active environment.

    Returns:
        Path or major.minor version string for the base Python interpreter.
    """
    resolved = Path(sys.executable).resolve()
    prefix = Path(sys.prefix).resolve()
    if not resolved.is_relative_to(prefix):
        return str(resolved)
    candidate = (
        Path(sys.base_prefix) / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
    )
    if candidate.is_file():
        return str(candidate)
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def _clean_coverage_env(
    coverage_file: Path,
    *,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated subprocess environment pointing coverage at a temp file.

    Returns:
        Environment dictionary safe for isolated coverage runs.
    """
    env = isolated_git_env(strip_virtual_env=True)
    for key in (
        "UV_PROJECT_ENVIRONMENT",
        "PYTHONPATH",
        "PYTHONSTARTUP",
    ):
        env.pop(key, None)
    for key in [k for k in env if k.startswith(("PYTEST_", "COVERAGE_"))]:
        env.pop(key, None)
    env["COVERAGE_FILE"] = str(coverage_file)
    if extra:
        env.update(extra)
    return env


def _snapshot_coverage_files(directory: Path) -> dict[str, tuple[int, bytes]]:
    """Capture mtime_ns and content of any `.coverage` or `.coverage.*` files in `directory`.

    Returns:
        Mapping from coverage filename to `(mtime_ns, content_bytes)`.
    """
    return {
        path.name: (path.stat().st_mtime_ns, path.read_bytes())
        for path in sorted(directory.iterdir())
        if path.name == ".coverage" or path.name.startswith(".coverage.")
    }


def _function_body_lines(source_path: Path, function_name: str) -> set[int]:
    """Return executable statement line numbers inside the named top-level function.

    Returns:
        Set of 1-based line numbers for executable statements in `function_name`.

    Raises:
        AssertionError: If `function_name` is not found in `source_path`.
    """
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            return {
                child.lineno
                for child in ast.walk(node)
                if isinstance(
                    child,
                    (
                        ast.Assign,
                        ast.AugAssign,
                        ast.AnnAssign,
                        ast.If,
                        ast.Expr,
                        ast.Raise,
                        ast.Return,
                    ),
                )
                and not (
                    isinstance(child, ast.Expr)
                    and isinstance(child.value, ast.Constant)
                    and isinstance(child.value.value, str)
                )
            }
    msg = f"function {function_name!r} not found in {source_path}"
    raise AssertionError(msg)


async def _run_proc(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> ProcessResult:
    """Run a child process through anyio and decode its output.

    Returns:
        Decoded process return code, stdout, and stderr.
    """
    proc = await anyio.run_process(cmd, cwd=cwd, env=env, check=False)
    return ProcessResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


async def _run_synthetic_coverage(
    tmp_path: Path,
    pkg_name: str,
    module_code: str,
    driver_code: str,
) -> tuple[ProcessResult, dict[str, object]]:
    """Run coverage under the repo `.coveragerc` against a temporary package.

    Returns:
        Tuple of `(report_process_result, decoded_json_report)`.
    """
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir(exist_ok=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "mod.py").write_text(module_code, encoding="utf-8")
    driver = tmp_path / f"drive_{pkg_name}.py"
    driver.write_text(driver_code, encoding="utf-8")

    cov_file = tmp_path / f".coverage.{pkg_name}"
    cov_json = tmp_path / f"cov_{pkg_name}.json"
    env = _clean_coverage_env(cov_file, extra={"PYTHONPATH": str(tmp_path)})

    erase_res = await _run_proc(
        [sys.executable, "-m", "coverage", "erase", f"--rcfile={COVERAGERC}"],
        cwd=tmp_path,
        env=env,
    )
    assert erase_res.returncode == 0, erase_res.stdout + erase_res.stderr

    run_res = await _run_proc(
        [
            sys.executable,
            "-m",
            "coverage",
            "run",
            f"--rcfile={COVERAGERC}",
            f"--source={pkg_name}",
            str(driver),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert run_res.returncode == 0, run_res.stdout + run_res.stderr

    combine_res = await _run_proc(
        [sys.executable, "-m", "coverage", "combine", f"--rcfile={COVERAGERC}", "--quiet"],
        cwd=tmp_path,
        env=env,
    )
    assert combine_res.returncode == 0, combine_res.stdout + combine_res.stderr

    report_res = await _run_proc(
        [
            sys.executable,
            "-m",
            "coverage",
            "report",
            f"--rcfile={COVERAGERC}",
            f"--fail-under={EXPECTED_FLOOR}",
        ],
        cwd=tmp_path,
        env=env,
    )

    json_res = await _run_proc(
        [sys.executable, "-m", "coverage", "json", f"--rcfile={COVERAGERC}", "-o", str(cov_json)],
        cwd=tmp_path,
        env=env,
    )
    assert json_res.returncode == 0, json_res.stdout + json_res.stderr
    report_data: dict[str, object] = json.loads(cov_json.read_text(encoding="utf-8"))
    return report_res, report_data


async def _run_subprocess_cli_coverage_on_backend(
    workdir: Path,
    cov_file: Path,
    cov_json: Path,
    subproc_test: Path,
    backend_name: str,
) -> dict[str, set[int]]:
    """Measure coverage from an anyio subprocess-only pytest run on one backend.

    Returns:
        Mapping from resolved package source path string to executed line numbers.
    """
    expected_cls = _BACKEND_CLASS_NAMES[backend_name]
    await anyio.Path(subproc_test).write_text(
        "import shutil, sys\n"
        "from pathlib import Path\n"
        "import anyio\n"
        "import anyio.lowlevel\n"
        "import pytest\n"
        "\n"
        "@pytest.fixture(scope='module')\n"
        "def anyio_backend() -> str:\n"
        f"    return {backend_name!r}\n"
        "\n"
        "@pytest.mark.anyio\n"
        "async def test_installed_command_and_module_only() -> None:\n"
        "    backend_cls = anyio.lowlevel.current_token().backend_class.__name__\n"
        f"    assert backend_cls == {expected_cls!r}\n"
        '    script = shutil.which("transect-firth", path=str(Path(sys.executable).parent))\n'
        "    assert script is not None\n"
        '    r_script = await anyio.run_process([script, "--version"], check=False)\n'
        "    assert r_script.returncode == 0\n"
        "    r_mod = await anyio.run_process(\n"
        '        [sys.executable, "-I", "-m", "transect_firth", "--version"],\n'
        "        check=False,\n"
        "    )\n"
        "    assert r_mod.returncode == 0\n",
        encoding="utf-8",
    )
    env = _clean_coverage_env(cov_file)

    erase_res = await _run_proc(
        [sys.executable, "-m", "coverage", "erase", f"--rcfile={COVERAGERC}"],
        cwd=workdir,
        env=env,
    )
    assert erase_res.returncode == 0, erase_res.stdout + erase_res.stderr

    run_res = await _run_proc(
        [
            sys.executable,
            "-m",
            "coverage",
            "run",
            f"--rcfile={COVERAGERC}",
            "-m",
            "pytest",
            "--noconftest",
            "-o",
            "addopts=",
            str(subproc_test),
        ],
        cwd=workdir,
        env=env,
    )
    assert run_res.returncode == 0, run_res.stdout + run_res.stderr

    parallel_files = sorted(cov_file.parent.glob(f"{cov_file.name}.*"))
    assert len(parallel_files) >= MIN_PARALLEL_FILES_WITH_SUBPROCESSES, (
        f"expected parent + two subprocess data files on {backend_name}, found {parallel_files}"
    )

    combine_res = await _run_proc(
        [sys.executable, "-m", "coverage", "combine", f"--rcfile={COVERAGERC}", "--quiet"],
        cwd=workdir,
        env=env,
    )
    assert combine_res.returncode == 0, combine_res.stdout + combine_res.stderr

    json_res = await _run_proc(
        [sys.executable, "-m", "coverage", "json", f"--rcfile={COVERAGERC}", "-o", str(cov_json)],
        cwd=workdir,
        env=env,
    )
    assert json_res.returncode == 0, json_res.stdout + json_res.stderr
    cov_json_async = anyio.Path(cov_json)
    assert await cov_json_async.is_file(), json_res.stdout + json_res.stderr

    report = json.loads(await cov_json_async.read_text(encoding="utf-8"))
    files: dict[str, dict[str, object]] = report["files"]
    executed_by_path: dict[str, set[int]] = {}
    for name, data in files.items():
        raw_executed = data["executed_lines"]
        assert isinstance(raw_executed, list)
        resolved_name = str(await anyio.Path(name).resolve())
        executed_by_path[resolved_name] = {line for line in raw_executed if isinstance(line, int)}
    return executed_by_path


def test_coverage_floor_is_95_and_configured_in_one_place() -> None:
    """Combined line and branch coverage floor of 95% is configured solely in `Justfile`."""
    assert COVERAGERC.is_file(), f"missing {COVERAGERC}"

    parser = configparser.ConfigParser(interpolation=None)
    parser.read(COVERAGERC, encoding="utf-8")

    assert parser.getboolean("run", "branch") is True
    assert parser.getboolean("run", "parallel") is True
    assert parser.get("run", "source_pkgs").strip() == "transect_firth"
    assert "subprocess" in parser.get("run", "patch").split()
    assert parser.getboolean("report", "show_missing") is True
    assert parser.getint("report", "precision") == EXPECTED_PRECISION
    assert parser.getboolean("report", "include_namespace_packages") is True
    assert "fail_under" not in parser["report"]

    coveragerc_text = COVERAGERC.read_text(encoding="utf-8")
    assert not re.search(r"^\s*fail_under\s*=", coveragerc_text, re.MULTILINE)

    justfile_text = (REPO_ROOT / "Justfile").read_text(encoding="utf-8")
    floor_matches = re.findall(
        r'^\s*coverage_floor\s*:=\s*"([^"]+)"',
        justfile_text,
        re.MULTILINE,
    )
    assert floor_matches == [str(EXPECTED_FLOOR)], floor_matches
    assert '--fail-under "{{coverage_floor}}"' in justfile_text
    assert not re.search(r"--fail-under[=\s]+\d+", justfile_text)
    for var in (
        "COVERAGE_FILE",
        "COVERAGE_RCFILE",
        "COVERAGE_PROCESS_START",
        "COVERAGE_FORCE_CONFIG",
    ):
        assert var in justfile_text
    for subcmd in ("erase", "run", "combine", "report"):
        assert re.search(rf"coverage {subcmd}\b[^\n]*--rcfile=", justfile_text), (
            f"`coverage {subcmd}` in Justfile does not pass --rcfile="
        )

    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert not re.search(r"\bfail_under\b", pyproject_text)
    assert "[tool.coverage" not in pyproject_text


@pytest.mark.anyio
async def test_coverage_excludes_only_four_patterns_and_rejects_pragmas(tmp_path: Path) -> None:
    """Only TYPE_CHECKING, __main__, NotImplementedError, and @overload are excluded."""
    assert COVERAGERC.is_file(), f"missing {COVERAGERC}"

    parser = configparser.ConfigParser(interpolation=None)
    parser.read(COVERAGERC, encoding="utf-8")

    assert "exclude_also" not in parser["report"]
    assert "exclude_lines" in parser["report"]
    assert "partial_branches" in parser["report"]
    assert not parser.get("report", "partial_branches").strip()

    patterns = [
        line for line in parser.get("report", "exclude_lines").splitlines() if line.strip()
    ]
    assert len(patterns) == EXPECTED_EXCLUDE_COUNT

    allowed_res, _allowed_json = await _run_synthetic_coverage(
        tmp_path,
        "allowed_pkg",
        (
            "import typing\n"
            "from typing import TYPE_CHECKING, overload\n"
            "\n"
            "if TYPE_CHECKING:\n"
            "    import pathlib\n"
            "\n"
            "if typing.TYPE_CHECKING:\n"
            "    import os\n"
            "\n"
            "@overload\n"
            "def identity(val: int) -> int: ...\n"
            "@typing.overload\n"
            "def identity(val: str) -> str: ...\n"
            "def identity(val: int | str) -> int | str:\n"
            "    return val\n"
            "\n"
            "def unimplemented() -> None:\n"
            "    raise NotImplementedError\n"
            "\n"
            'if __name__ == "__main__":\n'
            "    print(identity(1))\n"
            "\n"
            "if __name__ == '__main__':\n"
            "    print(identity('single'))\n"
        ),
        "from allowed_pkg.mod import identity\nassert identity(1) == 1\n",
    )
    assert allowed_res.returncode == 0, allowed_res.stdout + allowed_res.stderr

    # Positive control (maintainer requirement): `# pragma: no cover` is still counted as missed.
    pragma_cover_res, pragma_cover_json = await _run_synthetic_coverage(
        tmp_path,
        "pragma_cover_pkg",
        (
            "def pick(flag: bool) -> int:\n"
            "    if flag:\n"
            "        return 1\n"
            "    return 2  # pragma: no cover\n"
        ),
        "from pragma_cover_pkg.mod import pick\nassert pick(True) == 1\n",
    )
    assert pragma_cover_res.returncode == COVERAGE_FLOOR_EXIT_CODE
    assert "fail-under=95" in (pragma_cover_res.stdout + pragma_cover_res.stderr)
    cover_files = pragma_cover_json["files"]
    assert isinstance(cover_files, dict)
    mod_report = next(val for name, val in cover_files.items() if name.endswith("mod.py"))
    assert PRAGMA_COVER_LINE in mod_report["missing_lines"]

    # Positive control: `# pragma: no branch` is still counted as a partial branch.
    pragma_branch_res, _ = await _run_synthetic_coverage(
        tmp_path,
        "pragma_branch_pkg",
        (
            "def choose(flag: bool) -> int:\n"
            "    value = 1\n"
            "    if flag:  # pragma: no branch\n"
            "        value = 2\n"
            "    return value\n"
        ),
        "from pragma_branch_pkg.mod import choose\nassert choose(True) == 2\n",
    )
    assert pragma_branch_res.returncode == COVERAGE_FLOOR_EXIT_CODE
    assert "fail-under=95" in (pragma_branch_res.stdout + pragma_branch_res.stderr)

    # Positive control: bare `...` outside `@overload` / `TYPE_CHECKING` is still counted.
    ellipsis_res, _ = await _run_synthetic_coverage(
        tmp_path,
        "ellipsis_pkg",
        ("def covered() -> int:\n    return 1\n\ndef stubbed() -> None:\n    ...\n"),
        "from ellipsis_pkg.mod import covered\nassert covered() == 1\n",
    )
    assert ellipsis_res.returncode == COVERAGE_FLOOR_EXIT_CODE
    assert "fail-under=95" in (ellipsis_res.stdout + ellipsis_res.stderr)

    # Positive control: trailing comments mimicking excluded patterns cannot hide uncovered lines.
    comment_spoof_res, _ = await _run_synthetic_coverage(
        tmp_path,
        "spoof_pkg",
        (
            "def pick(flag: bool) -> int:\n"
            "    if flag:\n"
            "        return 1\n"
            "    return 2  # if TYPE_CHECKING:\n"
        ),
        "from spoof_pkg.mod import pick\nassert pick(True) == 1\n",
    )
    assert comment_spoof_res.returncode == COVERAGE_FLOOR_EXIT_CODE
    assert "fail-under=95" in (comment_spoof_res.stdout + comment_spoof_res.stderr)


@pytest.mark.anyio
async def test_gitignore_excludes_coverage_data_files() -> None:
    """Coverage data files are ignored by Git even if coverage is invoked directly."""
    for candidate in (".coverage", ".coverage.host.12345.abc"):
        result = await run_git(REPO_ROOT, "check-ignore", "--quiet", candidate, check_ok=False)
        assert result.returncode == 0, f"{candidate!r} is not ignored by .gitignore"


@pytest.mark.anyio
async def test_coverage_erase_removes_stale_parallel_data_files(tmp_path: Path) -> None:
    """`coverage erase` removes stale `.coverage` and `.coverage.*` parallel files."""
    cov_file = tmp_path / ".coverage"
    parallel_file = tmp_path / ".coverage.stalehost.99999.abcdef"
    cov_file.write_text("stale", encoding="utf-8")
    parallel_file.write_text("stale-parallel", encoding="utf-8")

    env = _clean_coverage_env(cov_file)
    res = await _run_proc(
        [sys.executable, "-m", "coverage", "erase", f"--rcfile={COVERAGERC}"],
        cwd=tmp_path,
        env=env,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not cov_file.exists()
    assert not parallel_file.exists()


@pytest.mark.anyio
async def test_subprocess_cli_counts_toward_coverage_on_each_backend(
    tmp_path: Path,
    anyio_backend_name: str,
) -> None:
    """Code run only via anyio subprocesses counts toward coverage on both asyncio and trio."""
    before = _snapshot_coverage_files(REPO_ROOT)
    executed_by_path = await _run_subprocess_cli_coverage_on_backend(
        REPO_ROOT,
        tmp_path / ".coverage",
        tmp_path / f"coverage_{anyio_backend_name}.json",
        tmp_path / f"test_subproc_{anyio_backend_name}.py",
        anyio_backend_name,
    )
    assert _snapshot_coverage_files(REPO_ROOT) == before

    init_executed = executed_by_path.get(str(INIT_SOURCE.resolve()), set())
    main_executed = executed_by_path.get(str(MAIN_SOURCE.resolve()), set())
    cli_executed = executed_by_path.get(str(CLI_SOURCE.resolve()), set())

    assert init_executed, f"__init__.py not counted on {anyio_backend_name}"
    assert MAIN_IMPORT_LINE in main_executed, (
        f"__main__.py import line not counted on {anyio_backend_name}"
    )
    build_parser_lines = _function_body_lines(CLI_SOURCE, "build_parser")
    assert build_parser_lines.issubset(cli_executed), (
        f"subprocess-only build_parser lines {sorted(build_parser_lines - cli_executed)} "
        f"were not counted on {anyio_backend_name}"
    )


@pytest.mark.anyio
async def test_subprocess_coverage_preserves_preexisting_data_files(
    tmp_path: Path,
    anyio_backend_name: str,
) -> None:
    """Pre-existing `.coverage` / `.coverage.*` in the working root stay intact and pass."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    (workdir / ".coverage").write_bytes(b"preexisting-main-coverage")
    (workdir / ".coverage.preexisting.12345.abc").write_bytes(b"preexisting-parallel")
    before = _snapshot_coverage_files(workdir)

    cov_dir = tmp_path / "covdata"
    cov_dir.mkdir()
    await _run_subprocess_cli_coverage_on_backend(
        workdir,
        cov_dir / ".coverage",
        tmp_path / "coverage.json",
        tmp_path / f"test_subproc_preseeded_{anyio_backend_name}.py",
        anyio_backend_name,
    )
    assert _snapshot_coverage_files(workdir) == before


@pytest.mark.anyio
async def test_untested_branch_fails_combined_coverage_floor(tmp_path: Path) -> None:
    """With 100% line coverage, an untested branch below 95% combined fails the floor."""
    report_res, _ = await _run_synthetic_coverage(
        tmp_path,
        "sample_pkg",
        (
            "def choose(flag: bool) -> int:\n"
            "    value = 1\n"
            "    if flag:\n"
            "        value = 2\n"
            "    return value\n"
        ),
        "from sample_pkg.mod import choose\nassert choose(True) == 2\n",
    )
    combined = report_res.stdout + report_res.stderr
    assert report_res.returncode == COVERAGE_FLOOR_EXIT_CODE, combined
    assert "->" in combined
    assert "fail-under=95" in combined


@pytest.mark.anyio
async def test_unimported_namespace_subpackage_module_counts_and_fails_floor(
    tmp_path: Path,
) -> None:
    """An unimported module in a subdirectory without `__init__.py` counts and fails the floor."""
    pkg_dir = tmp_path / "ns_pkg"
    subns_dir = pkg_dir / "subns"
    subns_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    # Deliberately omit subns/__init__.py so subns is a PEP 420 namespace subpackage.
    (subns_dir / "unimported.py").write_text(
        "def never_called(x: int) -> int:\n    if x > 0:\n        return x\n    return 0\n",
        encoding="utf-8",
    )
    driver = tmp_path / "drive_ns.py"
    driver.write_text("import ns_pkg\nassert ns_pkg.VALUE == 1\n", encoding="utf-8")

    cov_file = tmp_path / ".coverage.ns_pkg"
    env = _clean_coverage_env(cov_file, extra={"PYTHONPATH": str(tmp_path)})

    erase_res = await _run_proc(
        [sys.executable, "-m", "coverage", "erase", f"--rcfile={COVERAGERC}"],
        cwd=tmp_path,
        env=env,
    )
    assert erase_res.returncode == 0, erase_res.stdout + erase_res.stderr

    run_res = await _run_proc(
        [
            sys.executable,
            "-m",
            "coverage",
            "run",
            f"--rcfile={COVERAGERC}",
            "--source=ns_pkg",
            str(driver),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert run_res.returncode == 0, run_res.stdout + run_res.stderr

    combine_res = await _run_proc(
        [sys.executable, "-m", "coverage", "combine", f"--rcfile={COVERAGERC}", "--quiet"],
        cwd=tmp_path,
        env=env,
    )
    assert combine_res.returncode == 0, combine_res.stdout + combine_res.stderr

    report_res = await _run_proc(
        [
            sys.executable,
            "-m",
            "coverage",
            "report",
            f"--rcfile={COVERAGERC}",
            f"--fail-under={EXPECTED_FLOOR}",
        ],
        cwd=tmp_path,
        env=env,
    )
    combined = report_res.stdout + report_res.stderr
    assert report_res.returncode == COVERAGE_FLOOR_EXIT_CODE, combined
    assert "unimported.py" in combined
    assert "fail-under=95" in combined


@pytest.mark.anyio
async def test_just_coverage_recipe_enforces_floor_despite_conflicting_coverage_rcfile(
    tmp_path: Path,
) -> None:
    """The real `just coverage` recipe enforces `.coveragerc` and 95% even with weak env."""
    repo = tmp_path / "repo with spaces"
    repo.mkdir()
    for name in (
        "Justfile",
        ".coveragerc",
        "pyproject.toml",
        "uv.lock",
        "pytest.ini",
        "README.md",
        "LICENSE",
    ):
        shutil.copy2(REPO_ROOT / name, repo / name)
    pkg = repo / "src" / "transect_firth"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        '__version__ = "0.0.0"\n'
        "def choose(flag: bool) -> int:\n"
        "    value = 1\n"
        "    if flag:\n"
        "        value = 2\n"
        "    return value\n",
        encoding="utf-8",
    )
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_min.py").write_text(
        (
            "from transect_firth import choose\n"
            "def test_one_branch() -> None:\n"
            "    assert choose(True) == 2\n"
        ),
        encoding="utf-8",
    )

    py_ver = _base_python()
    sync_env = _clean_coverage_env(tmp_path / "unused.coverage")
    sync_env.pop("COVERAGE_FILE", None)
    sync_env["UV_OFFLINE"] = "1"
    sync_env["UV_PYTHON"] = py_ver

    sync_res = await _run_proc(
        [
            _uv_bin(),
            "sync",
            "--frozen",
            "--offline",
            "--no-python-downloads",
            "--python",
            py_ver,
            "--quiet",
        ],
        cwd=repo,
        env=sync_env,
    )
    assert sync_res.returncode == 0, sync_res.stdout + sync_res.stderr

    weak_rc = tmp_path / "weak.coveragerc"
    weak_rc.write_text(
        "[run]\n"
        "branch = True\n"
        "source_pkgs = transect_firth\n"
        "parallel = True\n"
        "patch = subprocess\n"
        "\n"
        "[report]\n"
        "fail_under = 0\n",
        encoding="utf-8",
    )

    force_rc = tmp_path / "force.coveragerc"
    force_rc.write_text(
        "[run]\n"
        "branch = True\n"
        "source_pkgs = transect_firth\n"
        "parallel = True\n"
        "\n"
        "[report]\n"
        "exclude_lines =\n"
        "  .*\n",
        encoding="utf-8",
    )
    leaked_debug = repo / "leaked_coverage_debug.log"

    stale_repo_cov = repo / ".coverage"
    stale_repo_cov.write_bytes(b"stale-root-coverage-data")
    before_repo_cov = _snapshot_coverage_files(repo)

    just_env = sync_env.copy()
    just_env["COVERAGE_RCFILE"] = str(weak_rc)
    just_env["COVERAGE_FORCE_CONFIG"] = str(force_rc)
    just_env["COVERAGE_DEBUG"] = "config"
    just_env["COVERAGE_DEBUG_FILE"] = str(leaked_debug)
    just_env["COVERAGE_FILE"] = str(tmp_path / "hijacked.coverage")
    cov_res = await _run_proc([_just_bin(), "coverage"], cwd=repo, env=just_env)
    combined = cov_res.stdout + cov_res.stderr
    assert cov_res.returncode == COVERAGE_FLOOR_EXIT_CODE, combined
    assert "fail-under=95" in combined
    assert not (tmp_path / "hijacked.coverage").exists()
    assert not leaked_debug.exists()
    assert _snapshot_coverage_files(repo) == before_repo_cov
