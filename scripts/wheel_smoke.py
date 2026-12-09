# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Build and smoke-test the transect-firth wheel and source distribution offline.

By default, builds the sdist and wheel into a fresh temporary directory outside
the repository worktree so stale artifacts can never be picked up and nothing
is written to the worktree. Pre-built distributions can also be validated via
`--dist-dir DIR` or `--wheel PATH [--sdist PATH]`.
"""

import argparse
import importlib.abc
import importlib.metadata
import importlib.util
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import ModuleType

REQUIRED_SDIST_FILES: frozenset[str] = frozenset(
    {
        "PKG-INFO",
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "src/transect_firth/__init__.py",
        "src/transect_firth/__main__.py",
        "src/transect_firth/cli.py",
        "src/transect_firth/py.typed",
    }
)
ALLOWED_SDIST_TOP_LEVEL: frozenset[str] = frozenset(
    {
        ".gitignore",
        "PKG-INFO",
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "src",
        "tests",
    }
)
FORBIDDEN_SDIST_PARTS: frozenset[str] = frozenset(
    {
        ".scratch",
        "ai_tmp",
        "tickets",
        "fixtures",
        ".github",
        ".git",
        ".venv",
        "__pycache__",
        ".DS_Store",
        "Dockerfile",
        "Containerfile",
        ".dockerignore",
        ".containerignore",
        "docker",
        "containers",
        "compose.yaml",
        "compose.yml",
        "docker-compose.yaml",
        "docker-compose.yml",
    }
)
REQUIRED_PACKAGE_FILES: frozenset[str] = frozenset(
    {
        "transect_firth/__init__.py",
        "transect_firth/__main__.py",
        "transect_firth/cli.py",
        "transect_firth/py.typed",
    }
)
DEV_ONLY_MODULES: tuple[str, ...] = (
    "anyio",
    "coverage",
    "mypy",
    "prek",
    "pytest",
    "ruamel",
    "ruff",
    "trio",
)
STRIPPED_ENV_VARS: frozenset[str] = frozenset(
    {
        "VIRTUAL_ENV",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PROJECT",
        "UV_WORKING_DIR",
        "UV_NO_PROJECT",
        "UV_NO_DEV",
        "UV_NO_DEFAULT_GROUPS",
        "UV_NO_GROUP",
        "UV_NO_SYNC",
        "UV_ISOLATED",
        "UV_SYSTEM_PYTHON",
        "UV_NO_CONFIG",
        "UV_CONFIG_FILE",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "COVERAGE_FILE",
        "COVERAGE_RCFILE",
        "COVERAGE_PROCESS_START",
        "COVERAGE_PROCESS_CONFIG",
    }
)
STDLIB_ROOTS: frozenset[str] = frozenset(sys.stdlib_module_names) | frozenset(
    sys.builtin_module_names
)


class _SmokeError(Exception):
    """Raised when a packaging or clean-environment smoke assertion fails."""


@dataclass(frozen=True)
class _SmokeContext:
    """Shared offline runtime settings for one smoke-test run."""

    uv_bin: str
    base_python: str
    repo_root: Path
    tmp_dir: Path
    env: dict[str, str]


class _NonStdlibImportRecorder(importlib.abc.MetaPathFinder):
    """Record any attempted import outside `transect_firth` and the standard library."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> None:
        """Observe import lookups without resolving any module."""
        del path, target
        top = fullname.partition(".")[0]
        if top != "transect_firth" and top not in STDLIB_ROOTS:
            self.seen.append(fullname)


def _fail(message: str) -> int:
    sys.stderr.write(f"wheel_smoke: {message}\n")
    return 1


def _base_python() -> str:
    """Return the base Python interpreter matching the active environment."""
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


def _clean_env(*, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an offline subprocess environment free of ambient path overrides."""
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV_VARS}
    env["UV_OFFLINE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONSAFEPATH"] = "1"
    if extra:
        env.update(extra)
    return env


def _run(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved tool/venv executable, explicit arg vector, no shell
        list(cmd),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _format_cmd_failure(label: str, proc: subprocess.CompletedProcess[str]) -> str:
    detail = (proc.stderr or proc.stdout).strip()
    return f"{label} failed (exit {proc.returncode}): {detail}"


def _is_forbidden_sdist_part(part: str) -> bool:
    """Return whether a single path component is disallowed in the source distribution."""
    return (
        part in FORBIDDEN_SDIST_PARTS
        or part == ".coverage"
        or part.startswith((".coverage.", "Dockerfile.", "Containerfile."))
        or part.endswith((".Dockerfile", ".Containerfile"))
    )


def _read_sdist_members(sdist_path: Path) -> tuple[set[str], set[str]]:
    """Read an sdist archive and return its top-level prefixes and relative member paths.

    Returns:
        Tuple of `(top_level_prefixes, relative_member_paths)`.

    Raises:
        _SmokeError: If the sdist archive is unreadable, empty, or contains unsafe entries.
    """
    if not sdist_path.is_file() or not sdist_path.name.endswith(".tar.gz"):
        msg = f"invalid sdist path: {sdist_path}"
        raise _SmokeError(msg)

    try:
        with tarfile.open(sdist_path, "r:gz") as archive:
            members = archive.getmembers()
    except (OSError, tarfile.TarError) as exc:
        msg = f"cannot read sdist {sdist_path}: {exc}"
        raise _SmokeError(msg) from exc

    if not members:
        msg = f"sdist is empty: {sdist_path}"
        raise _SmokeError(msg)

    prefixes: set[str] = set()
    rel_paths: set[str] = set()
    for member in members:
        if member.issym() or member.islnk():
            msg = f"sdist contains link entry: {member.name!r}"
            raise _SmokeError(msg)
        raw = member.name.strip("/")
        if not raw:
            continue
        parts = Path(raw).parts
        if member.name.startswith("/") or ".." in parts:
            msg = f"sdist contains unsafe path: {member.name!r}"
            raise _SmokeError(msg)
        prefixes.add(parts[0])
        if len(parts) > 1:
            rel_paths.add("/".join(parts[1:]))
    return prefixes, rel_paths


def _validate_sdist(sdist_path: Path) -> None:
    """Validate that the sdist archive contains required files and omits forbidden ones.

    Raises:
        _SmokeError: If the sdist prefix, required files, or allowlist checks fail.
    """
    prefixes, rel_paths = _read_sdist_members(sdist_path)
    if len(prefixes) != 1 or not next(iter(prefixes)).startswith("transect_firth-"):
        msg = (
            "sdist top-level directory must be 'transect_firth-<version>', "
            f"found: {sorted(prefixes)}"
        )
        raise _SmokeError(msg)

    missing = sorted(REQUIRED_SDIST_FILES - rel_paths)
    if missing:
        msg = f"sdist is missing required files: {missing}"
        raise _SmokeError(msg)

    unexpected: list[str] = []
    forbidden: list[str] = []
    for rel in sorted(rel_paths):
        parts = Path(rel).parts
        if parts[0] not in ALLOWED_SDIST_TOP_LEVEL:
            unexpected.append(rel)
        if any(_is_forbidden_sdist_part(part) for part in parts) or rel.endswith((".pyc", ".pyo")):
            forbidden.append(rel)

    if forbidden:
        msg = f"sdist contains forbidden files: {forbidden}"
        raise _SmokeError(msg)
    if unexpected:
        msg = f"sdist contains unexpected files outside allowlist: {unexpected}"
        raise _SmokeError(msg)


def _check_sys_path_isolated(repo_root: Path) -> None:
    """Ensure `sys.path` contains no directory inside the repository source tree.

    Raises:
        _SmokeError: If `sys.path` contains an empty entry or a path inside `repo_root`.
    """
    repo_resolved = repo_root.resolve()
    for entry in sys.path:
        if not entry:
            msg = "empty working-directory entry present on sys.path"
            raise _SmokeError(msg)
        resolved = Path(entry).resolve()
        if resolved == repo_resolved or resolved.is_relative_to(repo_resolved):
            msg = f"sys.path entry points inside repository source tree: {resolved}"
            raise _SmokeError(msg)


def _check_package_location(package_file: str | None, venv_dir: Path, repo_root: Path) -> None:
    """Confirm `transect_firth` was imported from the clean venv, not the source tree.

    Raises:
        _SmokeError: If `package_file` is missing, inside `repo_root`, or outside `venv_dir`.
    """
    if package_file is None:
        msg = "transect_firth.__file__ is None"
        raise _SmokeError(msg)
    resolved = Path(package_file).resolve()
    venv_resolved = venv_dir.resolve()
    repo_resolved = repo_root.resolve()
    if resolved.is_relative_to(repo_resolved):
        msg = f"transect_firth imported from source tree: {resolved}"
        raise _SmokeError(msg)
    if not resolved.is_relative_to(venv_resolved):
        msg = f"transect_firth imported from outside clean venv ({venv_resolved}): {resolved}"
        raise _SmokeError(msg)


def _check_no_repo_pth(venv_dir: Path, repo_root: Path) -> None:
    """Ensure no .pth file in the clean venv points back into the repository.

    Raises:
        _SmokeError: If any `.pth` file under `venv_dir` references `repo_root`.
    """
    repo_paths = {str(repo_root), str(repo_root.resolve())}
    for pth in venv_dir.rglob("*.pth"):
        content = pth.read_text(encoding="utf-8", errors="replace")
        if any(target in content for target in repo_paths):
            msg = f"clean venv .pth file {pth} references repository root {repo_root}"
            raise _SmokeError(msg)


def _check_no_dev_modules() -> None:
    """Verify dev-only packages did not leak into the clean runtime environment.

    Raises:
        _SmokeError: If any dev-only module is importable in the clean venv.
    """
    leaked_dev = [mod for mod in DEV_ONLY_MODULES if importlib.util.find_spec(mod) is not None]
    if leaked_dev:
        msg = f"dev-only modules leaked into clean runtime venv: {leaked_dev}"
        raise _SmokeError(msg)


def _find_non_stdlib_loaded_modules(repo_root: Path) -> list[str]:
    """Return loaded module names outside the standard library and `transect_firth`."""
    repo_resolved = repo_root.resolve()
    allowed_roots = {"transect_firth", "__main__"}
    non_stdlib: list[str] = []
    for name, mod in sorted(sys.modules.items()):
        top = name.partition(".")[0]
        if top in allowed_roots:
            continue
        mod_file = getattr(mod, "__file__", None)
        file_bad = False
        if isinstance(mod_file, str):
            mod_path = Path(mod_file).resolve()
            file_bad = "site-packages" in mod_path.parts or mod_path.is_relative_to(repo_resolved)
        mod_paths = getattr(mod, "__path__", None)
        path_bad = mod_paths is not None and any(
            "site-packages" in Path(entry).resolve().parts
            or Path(entry).resolve().is_relative_to(repo_resolved)
            for entry in mod_paths
        )
        if top not in STDLIB_ROOTS or file_bad or path_bad:
            non_stdlib.append(name)
    return non_stdlib


def _classify_installed_files(
    version: str,
    expected_script: Path,
) -> tuple[bool, bool, set[str], list[str]]:
    """Partition installed distribution files into script, license, package, and stray entries.

    Returns:
        Tuple of `(script_found, license_found, package_files, stray_files)`.

    Raises:
        _SmokeError: If no installed files are recorded for `transect-firth`.
    """
    recorded = importlib.metadata.files("transect-firth")
    if not recorded:
        msg = "no installed files recorded for transect-firth"
        raise _SmokeError(msg)

    dist_info = f"transect_firth-{version}.dist-info/"
    script_found = False
    license_found = False
    package_files: set[str] = set()
    stray_files: list[str] = []

    for entry in recorded:
        posix = entry.as_posix()
        if Path(str(entry.locate())).resolve() == expected_script:
            script_found = True
        elif posix.startswith(dist_info):
            if posix == f"{dist_info}licenses/LICENSE":
                license_found = True
        elif posix.startswith("transect_firth/"):
            package_files.add(posix)
        else:
            stray_files.append(posix)

    return script_found, license_found, package_files, stray_files


def _check_installed_files(version: str) -> None:
    """Verify the wheel installed the package files, license, and console script only.

    Raises:
        _SmokeError: If required files are missing or unexpected/fixture files were installed.
    """
    expected_script = (Path(sys.executable).parent / "transect-firth").resolve()
    script_found, license_found, package_files, stray_files = _classify_installed_files(
        version, expected_script
    )
    if not script_found:
        msg = f"console script {expected_script} is not recorded in distribution files"
        raise _SmokeError(msg)
    if not license_found:
        msg = f"missing license file transect_firth-{version}.dist-info/licenses/LICENSE in wheel"
        raise _SmokeError(msg)
    missing_pkg = sorted(REQUIRED_PACKAGE_FILES - package_files)
    if missing_pkg:
        msg = f"wheel is missing required package files: {missing_pkg}"
        raise _SmokeError(msg)
    fixture_files = sorted(path for path in package_files if "fixtures" in Path(path).parts)
    if fixture_files:
        msg = f"wheel installed forbidden fixture files: {fixture_files}"
        raise _SmokeError(msg)
    if stray_files:
        msg = f"wheel installed unexpected files outside transect_firth/: {sorted(stray_files)}"
        raise _SmokeError(msg)


def _check_installed_metadata() -> None:
    """Verify core metadata, runtime dependencies, and console script entry point.

    Raises:
        _SmokeError: If wheel metadata, dependencies, or entry points do not match policy.
    """
    metadata = importlib.metadata.metadata("transect-firth")
    if metadata["Requires-Python"] != ">=3.14":
        msg = f"Requires-Python is {metadata['Requires-Python']!r}, expected '>=3.14'"
        raise _SmokeError(msg)
    if metadata["License-Expression"] != "Apache-2.0":
        msg = f"License-Expression is {metadata['License-Expression']!r}, expected 'Apache-2.0'"
        raise _SmokeError(msg)
    if metadata["Author"] != "Steven Cutting":
        msg = f"Author is {metadata['Author']!r}, expected 'Steven Cutting'"
        raise _SmokeError(msg)
    classifiers = metadata.get_all("Classifier") or []
    if "Typing :: Typed" not in classifiers:
        msg = "classifier 'Typing :: Typed' is missing from wheel metadata"
        raise _SmokeError(msg)
    requires = importlib.metadata.requires("transect-firth") or []
    if requires:
        msg = f"unexpected runtime dependencies declared in wheel metadata: {requires!r}"
        raise _SmokeError(msg)
    entry_points = sorted(
        (ep.group, ep.name, ep.value)
        for ep in importlib.metadata.distribution("transect-firth").entry_points
    )
    if entry_points != [("console_scripts", "transect-firth", "transect_firth.cli:main")]:
        msg = f"unexpected entry points: {entry_points!r}"
        raise _SmokeError(msg)


def _run_api_checks(venv_dir: Path, repo_root: Path) -> str:
    """Run clean-environment API assertions and verify stdlib-only imports.

    Returns:
        Installed `transect-firth` distribution version string.

    Raises:
        _SmokeError: If importing `transect_firth` fails, loads non-stdlib modules, or violates
            metadata/packaging invariants.
    """
    _check_sys_path_isolated(repo_root)
    _check_no_repo_pth(venv_dir, repo_root)
    _check_no_dev_modules()

    recorder = _NonStdlibImportRecorder()
    sys.meta_path.insert(0, recorder)
    try:
        import transect_firth  # ruff: ignore[import-outside-top-level]  Import is the probe subject and must run after recorder installation.
    except Exception as exc:
        attempted = sorted(set(recorder.seen))
        suffix = f"; attempted non-stdlib imports: {attempted}" if attempted else ""
        msg = f"import transect_firth failed ({exc}){suffix}"
        raise _SmokeError(msg) from exc
    finally:
        sys.meta_path.remove(recorder)

    if recorder.seen:
        msg = f"import transect_firth attempted non-stdlib imports: {sorted(set(recorder.seen))}"
        raise _SmokeError(msg)

    non_stdlib_loaded = _find_non_stdlib_loaded_modules(repo_root)
    if non_stdlib_loaded:
        msg = f"import transect_firth loaded non-stdlib modules: {non_stdlib_loaded}"
        raise _SmokeError(msg)
    if "transect_firth.cli" in sys.modules:
        msg = "import transect_firth eagerly loaded transect_firth.cli"
        raise _SmokeError(msg)

    _check_package_location(transect_firth.__file__, venv_dir, repo_root)

    expected_version = importlib.metadata.version("transect-firth")
    if not expected_version or transect_firth.__version__ != expected_version:
        msg = (
            f"transect_firth.__version__ is {transect_firth.__version__!r}, "
            f"metadata says {expected_version!r}"
        )
        raise _SmokeError(msg)
    if getattr(transect_firth, "__all__", None) != ["__version__"]:
        msg = f"transect_firth.__all__ is {getattr(transect_firth, '__all__', None)!r}"
        raise _SmokeError(msg)

    _check_installed_files(expected_version)
    _check_installed_metadata()
    return expected_version


def _probe_api(venv_dir: Path, repo_root: Path) -> int:
    """Verify `import transect_firth` works in clean env and loads only stdlib modules.

    Returns:
        Zero on success, or 1 if any API check fails.
    """
    try:
        version = _run_api_checks(venv_dir, repo_root)
    except _SmokeError as exc:
        return _fail(str(exc))

    sys.stdout.write(
        f"wheel_smoke api: transect_firth {version} imported from clean venv "
        "with stdlib-only imports and valid metadata\n"
    )
    return 0


def _assert_cli_exact(
    cmd: Sequence[str],
    *,
    label: str,
    expected_stdout: str,
    cwd: Path,
    env: dict[str, str],
) -> None:
    proc = _run(cmd, cwd=cwd, env=env)
    if proc.returncode != 0:
        raise _SmokeError(_format_cmd_failure(label, proc))
    if proc.stdout != expected_stdout or proc.stderr:
        msg = (
            f"{label} gave stdout={proc.stdout!r}, stderr={proc.stderr!r}, "
            f"expected {expected_stdout!r}"
        )
        raise _SmokeError(msg)


def _run_cli_checks(venv_dir: Path, repo_root: Path) -> str:
    """Run all CLI assertions in the clean runtime venv and return the version line.

    Returns:
        Expected `transect-firth <version>` output line without trailing newline.

    Raises:
        _SmokeError: If the console script or `python -m transect_firth` check fails.
    """
    _check_sys_path_isolated(repo_root)
    try:
        import transect_firth  # ruff: ignore[import-outside-top-level]  Probes the installed wheel inside the clean venv.
    except Exception as exc:
        msg = f"import transect_firth failed before CLI check: {exc}"
        raise _SmokeError(msg) from exc

    _check_package_location(transect_firth.__file__, venv_dir, repo_root)
    _check_no_repo_pth(venv_dir, repo_root)
    _check_no_dev_modules()

    expected_line = f"transect-firth {importlib.metadata.version('transect-firth')}\n"
    cwd = Path.cwd()
    env = _clean_env()

    _assert_cli_exact(
        [sys.executable, "-I", "-m", "transect_firth", "--version"],
        label="python -I -m transect_firth --version",
        expected_stdout=expected_line,
        cwd=cwd,
        env=env,
    )

    script = Path(sys.executable).with_name("transect-firth")
    if not script.is_file():
        msg = f"console script not found beside interpreter: {script}"
        raise _SmokeError(msg)

    header_lines = script.read_text(encoding="utf-8", errors="replace").splitlines()[:3]
    header = "\n".join(header_lines)
    if str(venv_dir.resolve()) not in header and str(venv_dir) not in header:
        msg = f"console script shebang does not point to clean venv ({venv_dir}): {header!r}"
        raise _SmokeError(msg)

    _assert_cli_exact(
        [str(script), "--version"],
        label="transect-firth --version",
        expected_stdout=expected_line,
        cwd=cwd,
        env=env,
    )

    help_proc = _run([str(script), "--help"], cwd=cwd, env=env)
    if help_proc.returncode != 0:
        raise _SmokeError(_format_cmd_failure("transect-firth --help", help_proc))
    if "--version" not in help_proc.stdout or help_proc.stderr:
        msg = f"transect-firth --help output missing --version or had stderr: {help_proc.stderr!r}"
        raise _SmokeError(msg)

    return expected_line.strip()


def _probe_cli(venv_dir: Path, repo_root: Path) -> int:
    """Verify the installed console script and `python -m transect_firth` in clean venv.

    Returns:
        Zero on success, or 1 if any CLI check fails.
    """
    try:
        version_text = _run_cli_checks(venv_dir, repo_root)
    except _SmokeError as exc:
        return _fail(str(exc))

    sys.stdout.write(
        f"wheel_smoke cli: {version_text} verified via console script and python -m\n"
    )
    return 0


def _resolve_single_artifact(directory: Path, pattern: str, kind: str) -> Path:
    matches = sorted(directory.glob(pattern))
    if len(matches) != 1:
        names = [path.name for path in matches]
        msg = f"expected one {kind} in {directory}, found {len(matches)}: {names}"
        raise _SmokeError(msg)
    return matches[0]


def _resolve_artifacts(
    args: argparse.Namespace,
    ctx: _SmokeContext,
) -> tuple[Path, Path | None]:
    """Build fresh artifacts into a temp dir or resolve already-built files.

    Returns:
        Tuple of `(wheel_path, sdist_path_or_none)`.

    Raises:
        _SmokeError: If building fails or expected artifacts are missing or ambiguous.
    """
    if args.dist_dir is not None:
        dist_dir = Path(args.dist_dir).resolve()
        if not dist_dir.is_dir():
            msg = f"dist directory does not exist: {dist_dir}"
            raise _SmokeError(msg)
        wheel = _resolve_single_artifact(dist_dir, "*.whl", "wheel")
        sdist = _resolve_single_artifact(dist_dir, "*.tar.gz", "sdist")
        return wheel, sdist

    if args.wheel is not None:
        wheel = Path(args.wheel).resolve()
        if not wheel.is_file() or wheel.suffix != ".whl":
            msg = f"wheel file does not exist or is not a .whl: {wheel}"
            raise _SmokeError(msg)
        sdist_path = Path(args.sdist).resolve() if args.sdist is not None else None
        return wheel, sdist_path

    build_dir = ctx.tmp_dir / "dist"
    build_dir.mkdir()
    build_proc = _run(
        [
            ctx.uv_bin,
            "build",
            "--offline",
            "--no-python-downloads",
            "--no-create-gitignore",
            "--python",
            ctx.base_python,
            "--out-dir",
            str(build_dir),
        ],
        cwd=ctx.repo_root,
        env=ctx.env,
    )
    if build_proc.returncode != 0:
        raise _SmokeError(_format_cmd_failure("uv build --offline", build_proc))
    wheel = _resolve_single_artifact(build_dir, "*.whl", "wheel")
    sdist = _resolve_single_artifact(build_dir, "*.tar.gz", "sdist")
    return wheel, sdist


def _run_probe_step(
    probe: str,
    *,
    venv_dir: Path,
    work_dir: Path,
    ctx: _SmokeContext,
) -> int:
    """Execute one isolated in-venv probe and forward its output.

    Returns:
        Exit status code of the isolated probe process.
    """
    venv_python = venv_dir / "bin" / "python"
    proc = _run(
        [
            str(venv_python),
            "-I",
            str(Path(__file__).resolve()),
            "--probe",
            probe,
            "--venv",
            str(venv_dir),
            "--repo-root",
            str(ctx.repo_root),
        ],
        cwd=work_dir,
        env=ctx.env,
    )
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.returncode != 0 and proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc.returncode


def _smoke_wheel(wheel_path: Path, ctx: _SmokeContext) -> int:
    """Install wheel + locked runtime deps into a fresh clean venv and run probes.

    Returns:
        Zero on success, or non-zero if environment setup or any probe fails.
    """
    work_dir = ctx.tmp_dir / "work"
    work_dir.mkdir()
    venv_dir = ctx.tmp_dir / "venv"

    venv_proc = _run(
        [
            ctx.uv_bin,
            "venv",
            "--offline",
            "--no-python-downloads",
            "--quiet",
            "--python",
            ctx.base_python,
            str(venv_dir),
        ],
        cwd=work_dir,
        env=ctx.env,
    )
    if venv_proc.returncode != 0:
        return _fail(_format_cmd_failure("uv venv", venv_proc))

    sync_env = ctx.env.copy()
    sync_env["UV_PROJECT_ENVIRONMENT"] = str(venv_dir)
    sync_proc = _run(
        [
            ctx.uv_bin,
            "sync",
            "--frozen",
            "--offline",
            "--no-python-downloads",
            "--no-default-groups",
            "--no-install-project",
            "--quiet",
            "--python",
            ctx.base_python,
        ],
        cwd=ctx.repo_root,
        env=sync_env,
    )
    if sync_proc.returncode != 0:
        return _fail(_format_cmd_failure("uv sync (locked runtime dependencies)", sync_proc))

    install_proc = _run(
        [
            ctx.uv_bin,
            "pip",
            "install",
            "--python",
            str(venv_dir),
            "--offline",
            "--no-index",
            "--no-deps",
            "--quiet",
            str(wheel_path),
        ],
        cwd=work_dir,
        env=ctx.env,
    )
    if install_proc.returncode != 0:
        return _fail(_format_cmd_failure("uv pip install (wheel)", install_proc))

    api_rc = _run_probe_step("api", venv_dir=venv_dir, work_dir=work_dir, ctx=ctx)
    if api_rc != 0:
        return api_rc

    return _run_probe_step("cli", venv_dir=venv_dir, work_dir=work_dir, ctx=ctx)


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Build wheel and sdist into a fresh temp dir and smoke-test them offline, "
            "or smoke-test already-built artifacts."
        ),
    )
    parser.add_argument(
        "--dist-dir",
        help="Directory containing one already-built .whl and one .tar.gz to smoke-test.",
    )
    parser.add_argument(
        "--wheel",
        help="Path to an already-built .whl file to smoke-test without rebuilding.",
    )
    parser.add_argument(
        "--sdist",
        help="Optional path to an already-built .tar.gz sdist to validate alongside --wheel.",
    )
    parser.add_argument("--probe", choices=("api", "cli"), help=argparse.SUPPRESS)
    parser.add_argument("--venv", help=argparse.SUPPRESS)
    parser.add_argument("--repo-root", help=argparse.SUPPRESS)

    args = parser.parse_args(list(argv))
    if args.probe is not None:
        if args.venv is None or args.repo_root is None:
            parser.error("--probe requires --venv and --repo-root")
        return args
    if args.dist_dir is not None and (args.wheel is not None or args.sdist is not None):
        parser.error("--dist-dir cannot be combined with --wheel or --sdist")
    if args.sdist is not None and args.wheel is None:
        parser.error("--sdist requires --wheel")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Run the wheel/sdist smoke test or an internal clean-venv probe.

    Returns:
        Zero on success, or non-zero if any packaging or runtime smoke check fails.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)

    if args.probe == "api":
        return _probe_api(Path(args.venv), Path(args.repo_root))
    if args.probe == "cli":
        return _probe_cli(Path(args.venv), Path(args.repo_root))

    uv_bin = shutil.which("uv")
    if uv_bin is None:
        return _fail("executable not found: uv")

    with tempfile.TemporaryDirectory(prefix="transect-firth-smoke-") as tmp:
        ctx = _SmokeContext(
            uv_bin=uv_bin,
            base_python=_base_python(),
            repo_root=Path(__file__).resolve().parent.parent,
            tmp_dir=Path(tmp),
            env=_clean_env(),
        )
        try:
            wheel_path, sdist_path = _resolve_artifacts(args, ctx)
            if sdist_path is not None:
                _validate_sdist(sdist_path)
                sys.stdout.write(f"wheel_smoke sdist: {sdist_path.name} passed contents check\n")
        except _SmokeError as exc:
            return _fail(str(exc))

        return _smoke_wheel(wheel_path, ctx)


if __name__ == "__main__":
    raise SystemExit(main())
