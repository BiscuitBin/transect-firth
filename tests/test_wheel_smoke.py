# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Tests for scripts/wheel_smoke.py packaging and clean-environment smoke checks."""

import base64
import hashlib
import io
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path

import anyio
import pytest

from git_helpers import ProcessResult, isolated_git_env, run_git

REPO_ROOT = Path(__file__).resolve().parent.parent
SMOKE_SCRIPT = REPO_ROOT / "scripts" / "wheel_smoke.py"


def _uv_bin() -> str:
    """Resolve the `uv` executable on PATH.

    Returns:
        Absolute path to `uv`.
    """
    uv = shutil.which("uv")
    assert uv is not None, "uv executable not found on PATH"
    return uv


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


def _clean_env(*, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an isolated offline environment free of ambient venv, git, and coverage vars.

    Returns:
        Clean environment dictionary for smoke-test subprocesses.
    """
    env = isolated_git_env(strip_virtual_env=True)
    for key in ("UV_PROJECT_ENVIRONMENT", "__PYVENV_LAUNCHER__"):
        env.pop(key, None)
    for key in [k for k in env if k.startswith(("PYTHON", "COVERAGE_"))]:
        env.pop(key, None)
    env["UV_OFFLINE"] = "1"
    if extra:
        env.update(extra)
    return env


async def _run_smoke(
    *args: str,
    script: Path = SMOKE_SCRIPT,
    cwd: Path = REPO_ROOT,
    extra_env: dict[str, str] | None = None,
) -> ProcessResult:
    """Run `scripts/wheel_smoke.py` through anyio and return its decoded result.

    Returns:
        Decoded process return code, stdout, and stderr.
    """
    proc = await anyio.run_process(
        [sys.executable, str(script), *args],
        cwd=cwd,
        env=_clean_env(extra=extra_env),
        check=False,
    )
    return ProcessResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


def _repack_wheel(
    source_wheel: Path,
    dest_wheel: Path,
    *,
    replace: dict[str, bytes] | None = None,
    remove: set[str] | None = None,
    add: dict[str, bytes] | None = None,
) -> Path:
    """Copy a wheel while modifying entries and recomputing its RECORD hashes.

    Returns:
        Path to the repacked wheel archive.
    """
    replace = replace or {}
    remove = remove or set()
    add = add or {}

    record_name: str | None = None
    entries: dict[str, bytes] = {}
    with zipfile.ZipFile(source_wheel, "r") as src:
        for info in src.infolist():
            if info.filename.endswith(".dist-info/RECORD"):
                record_name = info.filename
                continue
            if info.filename in remove:
                continue
            entries[info.filename] = replace.get(info.filename, src.read(info.filename))

    assert record_name is not None, f"no RECORD file in {source_wheel}"
    entries.update(add)

    dest_wheel.parent.mkdir(parents=True, exist_ok=True)
    record_lines: list[str] = []
    with zipfile.ZipFile(dest_wheel, "w", compression=zipfile.ZIP_DEFLATED) as dst:
        for name, data in sorted(entries.items()):
            dst.writestr(name, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record_lines.append(f"{name},sha256={digest},{len(data)}")
        record_lines.append(f"{record_name},,")
        dst.writestr(record_name, ("\n".join(record_lines) + "\n").encode("utf-8"))

    return dest_wheel


def _repack_sdist(source_sdist: Path, dest_sdist: Path, *, extra_files: dict[str, bytes]) -> Path:
    """Copy a source distribution tarball and inject extra archive members.

    Returns:
        Path to the repacked sdist tarball.
    """
    with (
        tarfile.open(source_sdist, "r:gz") as src,
        tarfile.open(dest_sdist, "w:gz") as dst,
    ):
        members = src.getmembers()
        assert members, f"empty sdist: {source_sdist}"
        root_prefix = members[0].name.split("/", 1)[0]
        for member in members:
            extracted = src.extractfile(member) if member.isfile() else None
            dst.addfile(member, extracted)
        for rel_path, content in sorted(extra_files.items()):
            info = tarfile.TarInfo(name=f"{root_prefix}/{rel_path}")
            info.size = len(content)
            info.mode = 0o644
            dst.addfile(info, io.BytesIO(content))
    return dest_sdist


@pytest.fixture(scope="module")
async def built_dist(
    tmp_path_factory: pytest.TempPathFactory,
    anyio_backend: str,
) -> tuple[Path, Path, Path]:
    """Build the wheel and sdist once offline into a temporary directory per backend.

    Returns:
        Tuple of `(dist_dir, wheel_path, sdist_path)`.
    """
    del anyio_backend
    dist_dir = tmp_path_factory.mktemp("built-dist")
    proc = await anyio.run_process(
        [
            _uv_bin(),
            "build",
            "--offline",
            "--no-python-downloads",
            "--no-create-gitignore",
            "--python",
            _base_python(),
            "--out-dir",
            str(dist_dir),
        ],
        cwd=REPO_ROOT,
        env=_clean_env(),
        check=False,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, stdout + stderr
    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    assert len(wheels) == 1, wheels
    assert len(sdists) == 1, sdists
    return dist_dir, wheels[0], sdists[0]


@pytest.mark.anyio
async def test_smoke_builds_into_fresh_temp_dir_and_leaves_worktree_clean() -> None:
    """Default mode builds into a temp dir, runs offline checks, and writes nothing to repo."""
    dist_in_repo = REPO_ROOT / "dist"
    existed_before = dist_in_repo.exists()

    result = await _run_smoke(
        extra_env={
            "PYTHONPATH": str(REPO_ROOT / "src"),
            "PYTHONWARNINGS": "always",
            "PYTHONSAFEPATH": "0",
            "PYTHONUSERBASE": "/nonexistent/userbase",
            "COVERAGE_FORCE_CONFIG": "/nonexistent/coveragerc",
            "__PYVENV_LAUNCHER__": "/nonexistent/python",
        },
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert dist_in_repo.exists() == existed_before


@pytest.mark.anyio
async def test_smoke_ignores_stale_broken_wheel_in_repo_dist(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """Default mode never picks up an old or broken wheel sitting in `<repo>/dist/`."""
    _dist_dir, wheel, _sdist = built_dist
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("pyproject.toml", "uv.lock", "README.md", "LICENSE", ".gitignore"):
        shutil.copy2(REPO_ROOT / name, repo / name)
    shutil.copytree(REPO_ROOT / "src", repo / "src")
    shutil.copytree(REPO_ROOT / "tests", repo / "tests")
    (repo / "scripts").mkdir()
    copied_smoke = repo / "scripts" / "wheel_smoke.py"
    shutil.copy2(SMOKE_SCRIPT, copied_smoke)

    stale_dist = repo / "dist"
    stale_dist.mkdir()
    _repack_wheel(
        wheel,
        stale_dist / wheel.name,
        replace={"transect_firth/__init__.py": b'raise RuntimeError("stale wheel picked up")\n'},
    )

    result = await _run_smoke(script=copied_smoke, cwd=repo)

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.anyio
async def test_smoke_accepts_prebuilt_dist_dir_and_explicit_artifacts(
    built_dist: tuple[Path, Path, Path],
) -> None:
    """`--dist-dir`, `--wheel --sdist`, and `--wheel` smoke-test prebuilt files without rebuild."""
    dist_dir, wheel, sdist = built_dist
    before_mtimes = {wheel.name: wheel.stat().st_mtime_ns, sdist.name: sdist.stat().st_mtime_ns}

    by_dir = await _run_smoke("--dist-dir", str(dist_dir))
    assert by_dir.returncode == 0, by_dir.stdout + by_dir.stderr
    after_mtimes = {wheel.name: wheel.stat().st_mtime_ns, sdist.name: sdist.stat().st_mtime_ns}
    assert after_mtimes == before_mtimes

    both = await _run_smoke("--wheel", str(wheel), "--sdist", str(sdist))
    assert both.returncode == 0, both.stdout + both.stderr

    wheel_only = await _run_smoke("--wheel", str(wheel))
    assert wheel_only.returncode == 0, wheel_only.stdout + wheel_only.stderr


@pytest.mark.anyio
async def test_smoke_rejects_multiple_or_missing_artifacts_in_dist_dir(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """A pre-built directory with an extra stale wheel/sdist or missing files is rejected."""
    _dist_dir, wheel, sdist = built_dist

    two_wheels = tmp_path / "two-wheels"
    two_wheels.mkdir()
    shutil.copy2(wheel, two_wheels / wheel.name)
    shutil.copy2(wheel, two_wheels / "transect_firth-0.0.0.dev0-py3-none-any.whl")
    shutil.copy2(sdist, two_wheels / sdist.name)
    res_wheels = await _run_smoke("--dist-dir", str(two_wheels))
    assert res_wheels.returncode != 0
    assert "wheel_smoke: expected one wheel" in res_wheels.stderr

    two_sdists = tmp_path / "two-sdists"
    two_sdists.mkdir()
    shutil.copy2(wheel, two_sdists / wheel.name)
    shutil.copy2(sdist, two_sdists / sdist.name)
    shutil.copy2(sdist, two_sdists / "transect_firth-0.0.0.dev0.tar.gz")
    res_sdists = await _run_smoke("--dist-dir", str(two_sdists))
    assert res_sdists.returncode != 0
    assert "wheel_smoke: expected one sdist" in res_sdists.stderr

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    res_empty = await _run_smoke("--dist-dir", str(empty_dir))
    assert res_empty.returncode != 0
    assert "wheel_smoke: expected one wheel" in res_empty.stderr


@pytest.mark.anyio
async def test_sdist_and_wheel_exclude_tickets_ci_fixtures_scratch_and_container_files(
    tmp_path: Path,
) -> None:
    """Building sdist or wheel directly omits tickets, CI, fixtures, scratch, and containers."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE", ".gitignore"):
        shutil.copy2(REPO_ROOT / name, repo / name)
    shutil.copytree(REPO_ROOT / "src", repo / "src")
    shutil.copytree(REPO_ROOT / "tests", repo / "tests")

    planted_forbidden = (
        ".scratch/bootstrap/issues/99-demo.md",
        "tickets/04-demo.md",
        ".github/workflows/ci.yml",
        "fixtures/sample.json",
        "tests/fixtures/broken.py",
        "tests/foo/fixtures/nested.py",
        "src/transect_firth/fixtures/nested.json",
        "ai_tmp/notes.txt",
        "Dockerfile",
        "Containerfile",
        ".dockerignore",
        ".containerignore",
        "docker/Dockerfile.prod",
        "compose.yaml",
        "tests/Dockerfile",
        "tests/Dockerfile-dev",
        "tests/Containerfile-prod",
        "tests/app.Dockerfile",
        "tests/app.Containerfile",
        "tests/docker/app.sh",
        "tests/containers/setup.sh",
        "tests/compose.yaml",
        "tests/compose.override.yaml",
        "tests/docker-compose.yml",
        "tests/.hadolint.yaml",
        "tests/docker-bake.hcl",
        "src/transect_firth/Dockerfile",
        "src/transect_firth/Dockerfile-dev",
        "src/transect_firth/docker/app.sh",
        "src/transect_firth/containers/setup.sh",
        "src/transect_firth/compose.yaml",
        "src/transect_firth/.hadolint.yaml",
        "src/transect_firth/docker-bake.hcl",
    )
    for rel in planted_forbidden:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("forbidden\n", encoding="utf-8")

    await run_git(repo, "init")
    await run_git(repo, "add", "-f", ".")
    await run_git(repo, "commit", "-m", "initial")

    sdist_dir = tmp_path / "sdist-out"
    sdist_proc = await anyio.run_process(
        [
            _uv_bin(),
            "build",
            "--offline",
            "--no-python-downloads",
            "--sdist",
            "--python",
            _base_python(),
            "--out-dir",
            str(sdist_dir),
        ],
        cwd=repo,
        env=_clean_env(),
        check=False,
    )
    assert sdist_proc.returncode == 0, sdist_proc.stdout.decode(
        "utf-8", errors="replace"
    ) + sdist_proc.stderr.decode("utf-8", errors="replace")
    sdists = sorted(sdist_dir.glob("*.tar.gz"))
    assert len(sdists) == 1

    with tarfile.open(sdists[0], "r:gz") as archive:
        rel_names = {
            member.name.split("/", 1)[1] for member in archive.getmembers() if "/" in member.name
        }

    assert {
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "src/transect_firth/__init__.py",
        "src/transect_firth/py.typed",
        "tests/test_api.py",
    }.issubset(rel_names)
    leaked_sdist = [rel for rel in planted_forbidden if rel in rel_names]
    assert leaked_sdist == [], f"sdist leaked forbidden files: {leaked_sdist}"

    wheel_dir = tmp_path / "wheel-out"
    wheel_proc = await anyio.run_process(
        [
            _uv_bin(),
            "build",
            "--offline",
            "--no-python-downloads",
            "--wheel",
            "--python",
            _base_python(),
            "--out-dir",
            str(wheel_dir),
        ],
        cwd=repo,
        env=_clean_env(),
        check=False,
    )
    assert wheel_proc.returncode == 0, wheel_proc.stdout.decode(
        "utf-8", errors="replace"
    ) + wheel_proc.stderr.decode("utf-8", errors="replace")
    wheels = sorted(wheel_dir.glob("*.whl"))
    assert len(wheels) == 1

    with zipfile.ZipFile(wheels[0], "r") as zf:
        wheel_pkg_names = {name for name in zf.namelist() if name.startswith("transect_firth/")}
    assert wheel_pkg_names == {
        "transect_firth/__init__.py",
        "transect_firth/__main__.py",
        "transect_firth/_validate_duckdb.py",
        "transect_firth/app.py",
        "transect_firth/cli.py",
        "transect_firth/definition.py",
        "transect_firth/file_id.py",
        "transect_firth/file_store.py",
        "transect_firth/layout.py",
        "transect_firth/ledger.py",
        "transect_firth/serving.py",
        "transect_firth/storage.py",
        "transect_firth/validator.py",
        "transect_firth/py.typed",
    }, wheel_pkg_names


@pytest.mark.anyio
@pytest.mark.parametrize(
    "leaked_path",
    [
        ".scratch/bootstrap/issues/04.md",
        "tickets/04-demo.md",
        ".github/workflows/ci.yml",
        "fixtures/sample.json",
        "tests/fixtures/broken.py",
        "tests/foo/fixtures/nested.py",
        "src/transect_firth/fixtures/nested.json",
        "ai_tmp/scratch.txt",
        "Dockerfile",
        "Containerfile",
        ".dockerignore",
        ".containerignore",
        "docker/Dockerfile.prod",
        "tests/Dockerfile",
        "tests/Dockerfile-dev",
        "tests/app.Dockerfile",
        "tests/docker/app.sh",
        "tests/containers/setup.sh",
        "tests/compose.yaml",
        "tests/compose.override.yaml",
        "tests/docker-compose.yml",
        "tests/.hadolint.yaml",
        "tests/docker-bake.hcl",
    ],
)
async def test_smoke_rejects_sdist_containing_forbidden_files(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
    leaked_path: str,
) -> None:
    """The smoke script fails on tickets, CI config, fixtures, scratch, or container files."""
    _dist_dir, wheel, sdist = built_dist
    bad_sdist = _repack_sdist(
        sdist,
        tmp_path / sdist.name,
        extra_files={leaked_path: b"leaked\n"},
    )
    result = await _run_smoke("--wheel", str(wheel), "--sdist", str(bad_sdist))
    assert result.returncode != 0
    assert leaked_path in result.stderr or Path(leaked_path).parts[0] in result.stderr


@pytest.mark.anyio
@pytest.mark.parametrize(
    "forbidden_pkg_path",
    [
        "transect_firth/Dockerfile",
        "transect_firth/fixtures/nested.json",
        "transect_firth/compose.yaml",
        "transect_firth/.hadolint.yaml",
    ],
)
async def test_smoke_rejects_wheel_containing_forbidden_package_files(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
    forbidden_pkg_path: str,
) -> None:
    """Direct `--wheel` validation rejects forbidden files packaged inside `transect_firth/`."""
    _dist_dir, wheel, _sdist = built_dist
    bad_wheel = _repack_wheel(
        wheel,
        tmp_path / "forbidden" / wheel.name,
        add={forbidden_pkg_path: b"leaked\n"},
    )
    result = await _run_smoke("--wheel", str(bad_wheel))
    assert result.returncode != 0
    assert forbidden_pkg_path in result.stderr


@pytest.mark.anyio
async def test_smoke_handles_dot_sdist_entries_and_rejects_mismatched_version(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """`.` / `./` tar dirs pass cleanly; mismatched sdist/wheel versions fail cleanly."""
    _dist_dir, wheel, sdist = built_dist

    dot_sdist = tmp_path / "dot" / sdist.name
    dot_sdist.parent.mkdir(parents=True)
    with (
        tarfile.open(sdist, "r:gz") as src,
        tarfile.open(dot_sdist, "w:gz") as dst,
    ):
        for dot_name in (".", "./"):
            dot_info = tarfile.TarInfo(name=dot_name)
            dot_info.type = tarfile.DIRTYPE
            dot_info.mode = 0o755
            dst.addfile(dot_info)
        for member in src.getmembers():
            extracted = src.extractfile(member) if member.isfile() else None
            dst.addfile(member, extracted)
    res_dot = await _run_smoke("--wheel", str(wheel), "--sdist", str(dot_sdist))
    assert res_dot.returncode == 0, res_dot.stdout + res_dot.stderr

    mismatched_sdist = tmp_path / "mismatch" / "transect_firth-9.9.9.tar.gz"
    mismatched_sdist.parent.mkdir(parents=True)
    with (
        tarfile.open(sdist, "r:gz") as src,
        tarfile.open(mismatched_sdist, "w:gz") as dst,
    ):
        for member in src.getmembers():
            extracted = src.extractfile(member) if member.isfile() else None
            rest = member.name.split("/", 1)[1] if "/" in member.name else ""
            renamed = tarfile.TarInfo(
                name=f"transect_firth-9.9.9/{rest}" if rest else "transect_firth-9.9.9"
            )
            renamed.size = member.size
            renamed.mode = member.mode
            renamed.type = member.type
            dst.addfile(renamed, extracted)
    res_mismatch = await _run_smoke("--wheel", str(wheel), "--sdist", str(mismatched_sdist))
    assert res_mismatch.returncode != 0
    assert "top-level directory" in res_mismatch.stderr


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kind", "tar_type", "linkname"),
    [
        ("symlink", tarfile.SYMTYPE, "pyproject.toml"),
        ("fifo", tarfile.FIFOTYPE, ""),
    ],
)
async def test_smoke_rejects_non_regular_sdist_entries(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
    kind: str,
    tar_type: bytes,
    linkname: str,
) -> None:
    """Symlink and FIFO entries in an sdist archive are rejected cleanly."""
    _dist_dir, wheel, sdist = built_dist
    special_sdist = tmp_path / kind / sdist.name
    special_sdist.parent.mkdir(parents=True)
    with (
        tarfile.open(sdist, "r:gz") as src,
        tarfile.open(special_sdist, "w:gz") as dst,
    ):
        members = src.getmembers()
        root_prefix = members[0].name.split("/", 1)[0]
        for member in members:
            extracted = src.extractfile(member) if member.isfile() else None
            dst.addfile(member, extracted)
        special_info = tarfile.TarInfo(name=f"{root_prefix}/tests/{kind}_entry")
        special_info.type = tar_type
        special_info.linkname = linkname
        dst.addfile(special_info)
    res_special = await _run_smoke("--wheel", str(wheel), "--sdist", str(special_sdist))
    assert res_special.returncode != 0
    assert "non-regular entry" in res_special.stderr


@pytest.mark.anyio
async def test_smoke_fails_on_broken_wheel_import(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """A wheel whose package raises on import fails the smoke test."""
    _dist_dir, wheel, _sdist = built_dist
    broken = _repack_wheel(
        wheel,
        tmp_path / wheel.name,
        replace={"transect_firth/__init__.py": b'raise RuntimeError("broken wheel")\n'},
    )
    result = await _run_smoke("--wheel", str(broken))
    assert result.returncode != 0
    assert "broken wheel" in result.stderr


@pytest.mark.anyio
async def test_smoke_fails_on_non_stdlib_imports_direct_conditional_and_bundled(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """Direct, conditional, and bundled non-stdlib imports all fail the clean API check."""
    _dist_dir, wheel, _sdist = built_dist

    direct = _repack_wheel(
        wheel,
        tmp_path / "direct" / wheel.name,
        replace={
            "transect_firth/__init__.py": (
                b"import anyio\n"
                b"from importlib.metadata import version\n"
                b'__version__ = version("transect-firth")\n'
                b'__all__ = ["__version__"]\n'
            )
        },
    )
    res_direct = await _run_smoke("--wheel", str(direct))
    assert res_direct.returncode != 0
    assert "anyio" in res_direct.stderr

    conditional = _repack_wheel(
        wheel,
        tmp_path / "conditional" / wheel.name,
        replace={
            "transect_firth/__init__.py": (
                b"try:\n"
                b"    import anyio\n"
                b"except ImportError:\n"
                b"    anyio = None\n"
                b"from importlib.metadata import version\n"
                b'__version__ = version("transect-firth")\n'
                b'__all__ = ["__version__"]\n'
            )
        },
    )
    res_cond = await _run_smoke("--wheel", str(conditional))
    assert res_cond.returncode != 0
    assert "anyio" in res_cond.stderr

    bundled = _repack_wheel(
        wheel,
        tmp_path / "bundled" / wheel.name,
        add={"thirdparty_helper.py": b"VALUE = 1\n"},
        replace={
            "transect_firth/__init__.py": (
                b"import thirdparty_helper\n"
                b"from importlib.metadata import version\n"
                b'__version__ = version("transect-firth")\n'
                b'__all__ = ["__version__"]\n'
            )
        },
    )
    res_bundled = await _run_smoke("--wheel", str(bundled))
    assert res_bundled.returncode != 0
    assert "thirdparty_helper" in res_bundled.stderr


@pytest.mark.anyio
async def test_smoke_fails_on_missing_py_typed_and_version_mismatch(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """Missing `py.typed`, mismatched `__version__`, or missing `__version__` fails cleanly."""
    _dist_dir, wheel, _sdist = built_dist

    no_py_typed = _repack_wheel(
        wheel,
        tmp_path / "no_py_typed" / wheel.name,
        remove={"transect_firth/py.typed"},
    )
    res_typed = await _run_smoke("--wheel", str(no_py_typed))
    assert res_typed.returncode != 0
    assert "py.typed" in res_typed.stderr

    wrong_version = _repack_wheel(
        wheel,
        tmp_path / "wrong_version" / wheel.name,
        replace={
            "transect_firth/__init__.py": b'__version__ = "9.9.9"\n__all__ = ["__version__"]\n'
        },
    )
    res_ver = await _run_smoke("--wheel", str(wrong_version))
    assert res_ver.returncode != 0
    assert "__version__" in res_ver.stderr

    missing_version = _repack_wheel(
        wheel,
        tmp_path / "missing_version" / wheel.name,
        replace={"transect_firth/__init__.py": b'__all__ = ["__version__"]\n'},
    )
    res_missing = await _run_smoke("--wheel", str(missing_version))
    assert res_missing.returncode != 0
    assert "__version__" in res_missing.stderr
    assert "Traceback" not in res_missing.stderr


@pytest.mark.anyio
async def test_smoke_fails_on_requirements_pyproject_does_not_declare(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """A wheel that requires more than `[project].dependencies` declares is rejected."""
    _dist_dir, wheel, _sdist = built_dist
    metadata_name = next(
        name for name in zipfile.ZipFile(wheel).namelist() if name.endswith(".dist-info/METADATA")
    )
    metadata = zipfile.ZipFile(wheel).read(metadata_name)

    extra = _repack_wheel(
        wheel,
        tmp_path / "extra" / wheel.name,
        replace={
            metadata_name: metadata.replace(
                b"Requires-Dist:", b"Requires-Dist: requests>=2\nRequires-Dist:", 1
            )
        },
    )
    result = await _run_smoke("--wheel", str(extra))
    assert result.returncode != 0
    assert "wheel metadata declares runtime dependencies" in result.stderr
    assert "requests>=2" in result.stderr


@pytest.mark.anyio
async def test_smoke_rejects_wheel_with_pth_hook_or_stdlib_shadow(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """Wheels injecting executable `.pth` hooks, stdlib shadows, or `sitecustomize` fail."""
    _dist_dir, wheel, _sdist = built_dist

    pth_wheel = _repack_wheel(
        wheel,
        tmp_path / "pth" / wheel.name,
        add={"evil.pth": b"import sys; sys.modules['pwned'] = sys\n"},
    )
    res_pth = await _run_smoke("--wheel", str(pth_wheel))
    assert res_pth.returncode != 0
    assert "executable startup hook" in res_pth.stderr

    shadow_wheel = _repack_wheel(
        wheel,
        tmp_path / "shadow" / wheel.name,
        add={"json.py": b"SHADOW = True\n"},
    )
    res_shadow = await _run_smoke("--wheel", str(shadow_wheel))
    assert res_shadow.returncode != 0
    assert "json.py" in res_shadow.stderr

    sitecustomize_wheel = _repack_wheel(
        wheel,
        tmp_path / "sitecustomize" / wheel.name,
        add={"sitecustomize.py": b"import sys\n"},
    )
    res_site = await _run_smoke("--wheel", str(sitecustomize_wheel))
    assert res_site.returncode != 0
    assert "sitecustomize.py" in res_site.stderr


@pytest.mark.anyio
async def test_smoke_fails_on_broken_cli_and_main_even_with_source_on_pythonpath(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """A broken wheel CLI or `__main__` fails even with healthy source on `PYTHONPATH`."""
    _dist_dir, wheel, _sdist = built_dist

    broken_cli = _repack_wheel(
        wheel,
        tmp_path / "broken_cli" / wheel.name,
        replace={
            "transect_firth/cli.py": (
                b"import sys\n"
                b"def main(*args, **kwargs):\n"
                b'    sys.stderr.write("deliberately broken cli\\n")\n'
                b"    raise SystemExit(1)\n"
            )
        },
    )
    res_cli = await _run_smoke(
        "--wheel",
        str(broken_cli),
        extra_env={"PYTHONPATH": str(REPO_ROOT / "src")},
    )
    assert res_cli.returncode != 0
    assert "deliberately broken cli" in res_cli.stderr

    broken_main = _repack_wheel(
        wheel,
        tmp_path / "broken_main" / wheel.name,
        replace={
            "transect_firth/__main__.py": (
                b"import sys\n"
                b'sys.stderr.write("deliberately broken __main__\\n")\n'
                b"raise SystemExit(1)\n"
            )
        },
    )
    res_main = await _run_smoke(
        "--wheel",
        str(broken_main),
        extra_env={"PYTHONPATH": str(REPO_ROOT / "src")},
    )
    assert res_main.returncode != 0
    assert "deliberately broken __main__" in res_main.stderr


@pytest.mark.anyio
async def test_smoke_fails_on_wheel_early_system_exit_and_os_exit(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """A wheel raising `SystemExit(0)` or calling `os._exit(0)` on import fails both probes."""
    _dist_dir, wheel, _sdist = built_dist

    api_sysexit = _repack_wheel(
        wheel,
        tmp_path / "api_sysexit" / wheel.name,
        replace={"transect_firth/__init__.py": b"raise SystemExit(0)\n"},
    )
    res_api_sys = await _run_smoke("--wheel", str(api_sysexit))
    assert res_api_sys.returncode != 0
    assert "SystemExit(0)" in res_api_sys.stderr

    api_osexit = _repack_wheel(
        wheel,
        tmp_path / "api_osexit" / wheel.name,
        replace={"transect_firth/__init__.py": b"import os\nos._exit(0)\n"},
    )
    res_api_os = await _run_smoke("--wheel", str(api_osexit))
    assert res_api_os.returncode != 0
    assert "api probe exited 0 without completing all assertions" in res_api_os.stderr

    # Under `-I -S` (API probe), `site` is not loaded; under `-I` (CLI probe), `site` is loaded.
    cli_sysexit = _repack_wheel(
        wheel,
        tmp_path / "cli_sysexit" / wheel.name,
        replace={
            "transect_firth/__init__.py": (
                b"import sys\n"
                b'if "site" in sys.modules:\n'
                b"    raise SystemExit(0)\n"
                b"from importlib.metadata import version\n"
                b'__version__ = version("transect-firth")\n'
                b'__all__ = ["__version__"]\n'
            )
        },
    )
    res_cli_sys = await _run_smoke("--wheel", str(cli_sysexit))
    assert res_cli_sys.returncode != 0
    assert "SystemExit(0)" in res_cli_sys.stderr

    cli_osexit = _repack_wheel(
        wheel,
        tmp_path / "cli_osexit" / wheel.name,
        replace={
            "transect_firth/__init__.py": (
                b"import os, sys\n"
                b'if "site" in sys.modules:\n'
                b"    os._exit(0)\n"
                b"from importlib.metadata import version\n"
                b'__version__ = version("transect-firth")\n'
                b'__all__ = ["__version__"]\n'
            )
        },
    )
    res_cli_os = await _run_smoke("--wheel", str(cli_osexit))
    assert res_cli_os.returncode != 0
    assert "cli probe exited 0 without completing all assertions" in res_cli_os.stderr

    # Attempting to scrape the completion token from sys.argv also fails because argv is scrubbed.
    spoof_argv = _repack_wheel(
        wheel,
        tmp_path / "spoof_argv" / wheel.name,
        replace={
            "transect_firth/__init__.py": (
                b"import os, sys\n"
                b'tok = sys.argv[-1] if len(sys.argv) > 1 else ""\n'
                b'sys.stdout.write(f"__WHEEL_SMOKE_COMPLETE__:api:{tok}\\n")\n'
                b"sys.stdout.flush()\n"
                b"os._exit(0)\n"
            )
        },
    )
    res_spoof = await _run_smoke("--wheel", str(spoof_argv))
    assert res_spoof.returncode != 0
    assert "api probe exited 0 without completing all assertions" in res_spoof.stderr
