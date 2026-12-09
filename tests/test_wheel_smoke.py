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
    for key in (
        "UV_PROJECT_ENVIRONMENT",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "COVERAGE_PROCESS_START",
        "COVERAGE_PROCESS_CONFIG",
        "COVERAGE_FILE",
        "COVERAGE_RCFILE",
    ):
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

    result = await _run_smoke(extra_env={"PYTHONPATH": str(REPO_ROOT / "src")})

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
async def test_sdist_allowlist_excludes_tickets_ci_fixtures_scratch_and_container_files(
    tmp_path: Path,
) -> None:
    """Building an sdist omits tickets, CI config, fixtures, scratch, and container build files."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE", ".gitignore"):
        shutil.copy2(REPO_ROOT / name, repo / name)
    shutil.copytree(REPO_ROOT / "src", repo / "src")
    shutil.copytree(REPO_ROOT / "tests", repo / "tests")

    (repo / ".scratch" / "bootstrap" / "issues").mkdir(parents=True)
    (repo / ".scratch" / "bootstrap" / "issues" / "99-demo.md").write_text(
        "# demo\n", encoding="utf-8"
    )
    (repo / "tickets").mkdir()
    (repo / "tickets" / "04-demo.md").write_text("# ticket\n", encoding="utf-8")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
    (repo / "fixtures").mkdir()
    (repo / "fixtures" / "sample.json").write_text("{}\n", encoding="utf-8")
    (repo / "tests" / "fixtures").mkdir(exist_ok=True)
    (repo / "tests" / "fixtures" / "broken.py").write_text("import asyncio\n", encoding="utf-8")
    (repo / "tests" / "foo" / "fixtures").mkdir(parents=True)
    (repo / "tests" / "foo" / "fixtures" / "nested.py").write_text(
        "import unittest\n", encoding="utf-8"
    )
    (repo / "src" / "transect_firth" / "fixtures").mkdir(parents=True)
    (repo / "src" / "transect_firth" / "fixtures" / "nested.json").write_text(
        "{}\n", encoding="utf-8"
    )
    (repo / "ai_tmp").mkdir()
    (repo / "ai_tmp" / "notes.txt").write_text("scratch\n", encoding="utf-8")
    (repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (repo / "Containerfile").write_text("FROM scratch\n", encoding="utf-8")
    (repo / ".dockerignore").write_text(".venv/\n", encoding="utf-8")
    (repo / ".containerignore").write_text(".venv/\n", encoding="utf-8")
    (repo / "docker").mkdir()
    (repo / "docker" / "Dockerfile.prod").write_text("FROM scratch\n", encoding="utf-8")
    (repo / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (repo / "tests" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    await run_git(repo, "init")
    await run_git(repo, "add", "-f", ".")
    await run_git(repo, "commit", "-m", "initial")

    out_dir = tmp_path / "dist"
    build_proc = await anyio.run_process(
        [
            _uv_bin(),
            "build",
            "--offline",
            "--no-python-downloads",
            "--sdist",
            "--python",
            _base_python(),
            "--out-dir",
            str(out_dir),
        ],
        cwd=repo,
        env=_clean_env(),
        check=False,
    )
    assert build_proc.returncode == 0, build_proc.stdout.decode(
        "utf-8", errors="replace"
    ) + build_proc.stderr.decode("utf-8", errors="replace")
    sdists = sorted(out_dir.glob("*.tar.gz"))
    assert len(sdists) == 1

    with tarfile.open(sdists[0], "r:gz") as archive:
        rel_names = [
            member.name.split("/", 1)[1] for member in archive.getmembers() if "/" in member.name
        ]

    assert "pyproject.toml" in rel_names
    assert "README.md" in rel_names
    assert "LICENSE" in rel_names
    assert "src/transect_firth/__init__.py" in rel_names
    assert "src/transect_firth/py.typed" in rel_names
    assert "tests/test_api.py" in rel_names
    for forbidden in (
        ".scratch",
        "tickets",
        ".github",
        "fixtures",
        "ai_tmp",
        "Dockerfile",
        "Containerfile",
        ".dockerignore",
        ".containerignore",
        "docker",
        "compose.yaml",
    ):
        leaked = [name for name in rel_names if forbidden in Path(name).parts]
        assert leaked == [], f"sdist leaked {forbidden}: {leaked}"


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
    """Missing `py.typed` or a `__version__` mismatch fails the smoke test."""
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
