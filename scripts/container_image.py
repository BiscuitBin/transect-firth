# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Build and smoke-test the transect-firth container image from the wheel.

`build` exports locked runtime dependencies (`uv export --frozen --no-dev --no-emit-project`),
stages only that file and a single built wheel into a fresh temporary directory, and invokes
`docker buildx build` without ever pushing.

`smoke` inspects a built image for Linux platform metadata, non-root user, and `transect-firth`
entrypoint, verifies `transect-firth --version` matches the expected package version under
`--network=none --read-only`, and runs an in-container hygiene probe.
"""

import argparse
import csv
import email.parser
import io
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_IMAGE_TAG = "transect-firth:local"
SUPPORTED_PLATFORMS: dict[str, str] = {
    "linux/amd64": "amd64",
    "linux/arm64": "arm64",
}
EXPECTED_IMAGE_PYTHON: tuple[int, int] = (3, 15)
# The first SQLite whose WAL mode cannot corrupt the ledger (decision 0014).
MINIMUM_IMAGE_SQLITE: tuple[int, int, int] = (3, 51, 3)
COMPLETION_MARKER_PREFIX = "__IMAGE_SMOKE_COMPLETE__"

STRIPPED_ENV_VARS: frozenset[str] = frozenset(
    {
        "VIRTUAL_ENV",
        "__PYVENV_LAUNCHER__",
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
    }
)
FORBIDDEN_IMAGE_MODULES: tuple[str, ...] = (
    "alliumpy",
    "coverage",
    "hatchling",
    "httpx2",
    "mypy",
    "pip",
    "prek",
    "pytest",
    "ruamel",
    "ruff",
    "setuptools",
    "tach",
    "wheel",
)
EXPECTED_ENTRYPOINT: tuple[str, ...] = ("/opt/venv/bin/transect-firth",)
FORBIDDEN_IMAGE_PATHS: tuple[str, ...] = (
    "/usr/local/bin/uv",
    "/opt/venv/bin/pip",
    "/opt/venv/bin/pip3",
    "/opt/venv/bin/activate",
    "/opt/venv/bin/activate_this.py",
    "/opt/venv/bin/deactivate.bat",
    "/opt/venv/bin/pydoc.bat",
    "/opt/venv/.gitignore",
    "/opt/venv/.lock",
    "/opt/venv/CACHEDIR.TAG",
    "/usr/share/python-wheels",
    "/usr/lib/python3.15/ensurepip",
    "/usr/lib/python3.15/turtledemo",
    "/usr/bin/pydoc3.15",
    "/usr/bin/apk",
    "/sbin/apk",
    "/lib/apk",
    "/usr/lib/apk",
    "/etc/apk",
    "/usr/share/apk",
    "/usr/share/doc/apk",
    "/var/cache/apk",
    "/var/lib/apk",
    "/build",
    "/src",
    "/tests",
    "/.scratch",
)
FORBIDDEN_VENV_FILENAMES: tuple[str, ...] = (
    "direct_url.json",
    "uv_cache.json",
    "REQUESTED",
)
FORBIDDEN_SBOM_PREFIXES: tuple[str, ...] = ("apk-tools-", "py3-pip-wheel-")
FORBIDDEN_PATH_TOOLS: tuple[str, ...] = ("apk", "uv", "pip", "pip3")


@dataclass(frozen=True)
class _BuildContext:
    """Validated inputs assembled into a single `docker buildx build` command."""

    dockerfile: Path
    staging_dir: Path
    wheel_name: str
    oci_staging_dest: Path | None


class _ImageError(Exception):
    """Raised when container image building or smoke verification fails."""


def _fail(message: str) -> int:
    sys.stderr.write(f"container_image: {message}\n")
    return 1


def _require_executable(name: str) -> str:
    """Resolve an executable on PATH.

    Returns:
        Absolute path to the executable.

    Raises:
        _ImageError: If the executable is not found on PATH.
    """
    resolved = shutil.which(name)
    if resolved is None:
        msg = f"executable not found on PATH: {name}"
        raise _ImageError(msg)
    return str(Path(resolved).absolute())


def _clean_env() -> dict[str, str]:
    """Build a sanitized environment free of ambient virtualenv and coverage overrides.

    Returns:
        Sanitized environment mapping for child processes.
    """
    return {
        k: v
        for k, v in os.environ.items()
        if k not in STRIPPED_ENV_VARS and not k.startswith(("PYTHON", "COVERAGE_"))
    }


def _host_linux_platform() -> str:
    """Map the current host architecture to its matching supported Linux OCI platform.

    Returns:
        `linux/amd64` or `linux/arm64`.

    Raises:
        _ImageError: If the host architecture is unsupported.
    """
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        return "linux/amd64"
    if machine in {"aarch64", "arm64"}:
        return "linux/arm64"
    msg = f"unsupported host architecture for default container platform: {machine!r}"
    raise _ImageError(msg)


def _parse_platforms(raw: str | None) -> tuple[str, ...]:
    """Parse and validate a comma-separated OCI platform list.

    Returns:
        Deduplicated tuple of validated platforms from `SUPPORTED_PLATFORMS`.

    Raises:
        _ImageError: If any platform is empty, duplicated, or unsupported.
    """
    if raw is None:
        return (_host_linux_platform(),)
    parts = [item.strip() for item in raw.split(",")]
    if not parts or any(not item for item in parts):
        msg = f"invalid empty platform entry in {raw!r}"
        raise _ImageError(msg)
    seen: set[str] = set()
    validated: list[str] = []
    for item in parts:
        if item not in SUPPORTED_PLATFORMS:
            supported = ", ".join(sorted(SUPPORTED_PLATFORMS))
            msg = f"unsupported platform {item!r} (supported: {supported})"
            raise _ImageError(msg)
        if item in seen:
            msg = f"duplicate platform {item!r}"
            raise _ImageError(msg)
        seen.add(item)
        validated.append(item)
    return tuple(validated)


def _parse_single_platform(raw: str | None) -> str | None:
    """Validate an optional single OCI platform string for `smoke`.

    Returns:
        Validated platform string or `None`.

    Raises:
        _ImageError: If the platform is unsupported.
    """
    if raw is None:
        return None
    if raw not in SUPPORTED_PLATFORMS:
        supported = ", ".join(sorted(SUPPORTED_PLATFORMS))
        msg = f"unsupported platform {raw!r} (supported: {supported})"
        raise _ImageError(msg)
    return raw


def _run_capture(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved tool executable, explicit argv, no shell
        list(cmd),
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_stream(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    label: str,
) -> None:
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved tool executable, explicit argv, no shell
        list(cmd),
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    if proc.returncode != 0:
        msg = f"{label} failed with exit code {proc.returncode}"
        raise _ImageError(msg)


def _format_failure(label: str, proc: subprocess.CompletedProcess[str]) -> str:
    detail = (proc.stderr or proc.stdout).strip()
    return f"{label} failed (exit {proc.returncode}): {detail}"


def _read_project_version(repo_root: Path) -> str:
    """Read `[project].version` from `pyproject.toml`.

    Returns:
        Package version string.

    Raises:
        _ImageError: If `pyproject.toml` is missing or lacks a string version.
    """
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        msg = f"missing pyproject.toml at {pyproject_path}"
        raise _ImageError(msg)
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not version.strip():
        msg = "pyproject.toml is missing a non-empty [project].version"
        raise _ImageError(msg)
    return version.strip()


def _extract_wheel_metadata_text(wheel_path: Path) -> str:
    """Read the single `.dist-info/METADATA` text from `wheel_path`.

    Returns:
        Decoded UTF-8 metadata text.

    Raises:
        _ImageError: If the archive does not contain exactly one `METADATA` entry.
    """
    with zipfile.ZipFile(wheel_path, "r") as zf:
        metadata_names = [name for name in zf.namelist() if name.endswith(".dist-info/METADATA")]
        if len(metadata_names) != 1:
            msg = f"expected one METADATA entry in {wheel_path.name}, found {metadata_names!r}"
            raise _ImageError(msg)
        return zf.read(metadata_names[0]).decode("utf-8")


def _read_wheel_version(wheel_path: Path) -> str:
    """Read `Version` from a wheel's `.dist-info/METADATA`.

    Returns:
        Wheel package version string.

    Raises:
        _ImageError: If the wheel archive or `METADATA` `Version` header is invalid.
    """
    if not wheel_path.is_file():
        msg = f"wheel not found: {wheel_path}"
        raise _ImageError(msg)
    try:
        raw_meta = _extract_wheel_metadata_text(wheel_path)
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError) as exc:
        msg = f"cannot read wheel metadata from {wheel_path}: {exc}"
        raise _ImageError(msg) from exc

    parsed = email.parser.Parser().parsestr(raw_meta)
    version = parsed.get("Version")
    if not isinstance(version, str) or not version.strip():
        msg = f"missing Version header in {wheel_path.name}"
        raise _ImageError(msg)
    return version.strip()


def _validate_wheel_path(wheel_path: Path) -> Path:
    """Validate that `wheel_path` is an existing `transect_firth-*.whl` file.

    Returns:
        Resolved path to the wheel file.

    Raises:
        _ImageError: If `wheel_path` does not exist or has an unexpected filename.
    """
    resolved = wheel_path.resolve()
    if not resolved.is_file():
        msg = f"wheel not found: {wheel_path}"
        raise _ImageError(msg)
    if not (resolved.name.startswith("transect_firth-") and resolved.name.endswith(".whl")):
        msg = f"unexpected wheel filename (expected transect_firth-*.whl): {resolved.name}"
        raise _ImageError(msg)
    return resolved


def _resolve_wheel(
    repo_root: Path,
    tmp_dir: Path,
    args: argparse.Namespace,
    *,
    uv_bin: str,
    env: dict[str, str],
) -> Path:
    """Resolve an explicit prebuilt wheel or build a fresh one into `tmp_dir`.

    Returns:
        Path to the single wheel archive to install in the container build stage.

    Raises:
        _ImageError: If prebuilt arguments are invalid or `uv build --wheel` fails.
    """
    wheel: Path | None = args.wheel
    dist_dir: Path | None = args.dist_dir
    if wheel is not None and dist_dir is not None:
        msg = "pass either --wheel or --dist-dir, not both"
        raise _ImageError(msg)
    if wheel is not None:
        return _validate_wheel_path(wheel)
    if dist_dir is not None:
        resolved_dir = dist_dir.resolve()
        if not resolved_dir.is_dir():
            msg = f"dist directory not found: {dist_dir}"
            raise _ImageError(msg)
        wheels = sorted(resolved_dir.glob("*.whl"))
        if len(wheels) != 1:
            msg = f"expected one wheel in {resolved_dir}, found {len(wheels)}: {wheels}"
            raise _ImageError(msg)
        return _validate_wheel_path(wheels[0])

    out_dir = tmp_dir / "dist"
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = _run_capture(
        [
            uv_bin,
            "build",
            "--wheel",
            "--no-create-gitignore",
            "--out-dir",
            str(out_dir),
        ],
        cwd=repo_root,
        env=env,
    )
    if proc.returncode != 0:
        raise _ImageError(_format_failure("uv build --wheel", proc))
    wheels = sorted(out_dir.glob("*.whl"))
    if len(wheels) != 1:
        msg = f"uv build produced {len(wheels)} wheel(s) in {out_dir}, expected 1"
        raise _ImageError(msg)
    return _validate_wheel_path(wheels[0])


def _export_locked_runtime_requirements(
    repo_root: Path,
    dest_file: Path,
    *,
    uv_bin: str,
    env: dict[str, str],
) -> None:
    """Export locked non-dev runtime dependencies via `uv export --frozen --no-dev`.

    Raises:
        _ImageError: If `uv export` fails or does not write `dest_file`.
    """
    proc = _run_capture(
        [
            uv_bin,
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--output-file",
            str(dest_file),
        ],
        cwd=repo_root,
        env=env,
    )
    if proc.returncode != 0:
        raise _ImageError(_format_failure("uv export --frozen --no-dev", proc))
    if not dest_file.is_file():
        msg = f"uv export did not write {dest_file}"
        raise _ImageError(msg)


def _format_oci_output_spec(dest: Path) -> str:
    """Format a single Buildx OCI exporter spec as CSV so paths cannot inject fields.

    Returns:
        Single CSV-encoded `--output` value with `type=oci` and `dest=<path>`.

    Raises:
        _ImageError: If `dest` contains line breaks incompatible with Buildx CSV options.
    """
    dest_str = str(dest)
    if "\n" in dest_str or "\r" in dest_str:
        msg = f"OCI layout destination cannot contain line breaks: {dest_str!r}"
        raise _ImageError(msg)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="")
    writer.writerow(["type=oci", f"dest={dest_str}"])
    return buf.getvalue()


def _assemble_buildx_cmd(
    docker_bin: str,
    ctx: _BuildContext,
    args: argparse.Namespace,
) -> list[str]:
    """Assemble the `docker buildx build` command line without ever adding `--push`.

    Returns:
        Complete argument vector for `docker buildx build`.
    """
    platforms = _parse_platforms(args.platform)
    tags: list[str] = args.tag or [DEFAULT_IMAGE_TAG]
    cmd = [docker_bin, "buildx", "build"]
    if args.builder:
        cmd.extend(["--builder", args.builder])
    cmd.extend(
        [
            "--file",
            str(ctx.dockerfile),
            "--platform",
            ",".join(platforms),
            "--build-arg",
            f"WHEEL_FILENAME={ctx.wheel_name}",
        ]
    )
    if args.no_cache:
        cmd.append("--no-cache")
    if args.iidfile is not None:
        args.iidfile.parent.mkdir(parents=True, exist_ok=True)
        cmd.extend(["--iidfile", str(args.iidfile)])
    if ctx.oci_staging_dest is not None:
        for tag in args.tag or []:
            cmd.extend(["--tag", tag])
        cmd.extend(["--output", _format_oci_output_spec(ctx.oci_staging_dest)])
    else:
        for tag in tags:
            cmd.extend(["--tag", tag])
        cmd.append("--load")
    cmd.append(str(ctx.staging_dir))
    return cmd


def _finalize_oci_layout(oci_staging_dest: Path, final_oci_dest: Path) -> None:
    """Verify the staged OCI archive exists and move it to the caller's destination path.

    Raises:
        _ImageError: If `docker buildx build` did not produce `oci_staging_dest`.
    """
    if not oci_staging_dest.is_file():
        msg = f"docker buildx build did not write OCI archive at {oci_staging_dest}"
        raise _ImageError(msg)
    final_oci_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(oci_staging_dest), str(final_oci_dest))


def _build_image(args: argparse.Namespace) -> None:
    """Stage wheel and locked runtime requirements and build the image with `docker buildx`.

    Raises:
        _ImageError: If validation, staging, or `docker buildx build` fails.
    """
    repo_root = Path(__file__).resolve().parent.parent
    dockerfile = repo_root / "Dockerfile"
    if not dockerfile.is_file():
        msg = f"missing Dockerfile at {dockerfile}"
        raise _ImageError(msg)

    platforms = _parse_platforms(args.platform)
    final_oci_dest: Path | None = None
    if args.oci_layout is not None:
        final_oci_dest = args.oci_layout.resolve()
        if final_oci_dest.exists() and final_oci_dest.is_dir():
            msg = f"--oci-layout destination is an existing directory: {final_oci_dest}"
            raise _ImageError(msg)

    uv_bin = _require_executable("uv")
    docker_bin = _require_executable("docker")
    env = _clean_env()

    with tempfile.TemporaryDirectory(prefix="transect-firth-image-") as raw_tmp:
        tmp_dir = Path(raw_tmp)
        wheel_path = _resolve_wheel(repo_root, tmp_dir, args, uv_bin=uv_bin, env=env)
        staging_dir = tmp_dir / "context"
        staging_dir.mkdir()
        _export_locked_runtime_requirements(
            repo_root,
            staging_dir / "requirements.txt",
            uv_bin=uv_bin,
            env=env,
        )
        shutil.copy2(wheel_path, staging_dir / wheel_path.name)

        oci_staging_dest = tmp_dir / "oci-layout.tar" if final_oci_dest is not None else None
        cmd = _assemble_buildx_cmd(
            docker_bin,
            _BuildContext(
                dockerfile=dockerfile,
                staging_dir=staging_dir,
                wheel_name=wheel_path.name,
                oci_staging_dest=oci_staging_dest,
            ),
            args,
        )
        _run_stream(cmd, cwd=repo_root, env=env, label="docker buildx build")
        if oci_staging_dest is not None and final_oci_dest is not None:
            _finalize_oci_layout(oci_staging_dest, final_oci_dest)

    tags: list[str] = args.tag or [DEFAULT_IMAGE_TAG]
    target_desc = (
        f"oci-layout={args.oci_layout}" if args.oci_layout is not None else ", ".join(tags)
    )
    sys.stdout.write(
        f"container_image build: built {target_desc} for {','.join(platforms)} "
        f"from {wheel_path.name}\n"
    )


def _is_non_root_user(raw_user: object) -> bool:
    """Check that an OCI `Config.User` value names a non-root user and non-root group.

    Returns:
        `True` if `raw_user` is a non-empty non-root specification, else `False`.
    """
    if not isinstance(raw_user, str):
        return False
    cleaned = raw_user.strip()
    if not cleaned:
        return False
    user_part, sep, group_part = cleaned.partition(":")
    if user_part in {"", "0", "root"}:
        return False
    return not (sep and group_part in {"", "0", "root"})


def _load_image_inspect(
    docker_bin: str,
    image: str,
    *,
    cwd: Path,
    env: dict[str, str],
) -> dict[str, object]:
    """Run `docker image inspect` and parse the resulting JSON object.

    Returns:
        Parsed image inspection mapping.

    Raises:
        _ImageError: If inspection fails or returns non-object JSON.
    """
    proc = _run_capture(
        [docker_bin, "image", "inspect", "--format", "{{json .}}", image],
        cwd=cwd,
        env=env,
    )
    if proc.returncode != 0:
        raise _ImageError(_format_failure(f"docker image inspect {image}", proc))

    try:
        parsed: object = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        msg = f"failed to parse docker image inspect output for {image}: {exc}"
        raise _ImageError(msg) from exc

    if not isinstance(parsed, dict) or not all(isinstance(k, str) for k in parsed):
        msg = f"unexpected docker image inspect JSON for {image}"
        raise _ImageError(msg)
    return {str(k): v for k, v in parsed.items()}


def _validate_image_platform(
    image: str,
    inspected: dict[str, object],
    expected_platform: str | None,
) -> str:
    """Validate inspected image `Os` and `Architecture` and return the OCI platform string.

    Returns:
        Validated OCI platform string (`linux/amd64` or `linux/arm64`).

    Raises:
        _ImageError: If OS is not Linux or architecture does not match.
    """
    os_name = inspected.get("Os")
    arch = inspected.get("Architecture")
    if os_name != "linux":
        msg = f"expected image Os='linux', got {os_name!r}"
        raise _ImageError(msg)
    if expected_platform is not None:
        expected_arch = SUPPORTED_PLATFORMS[expected_platform]
        if arch != expected_arch:
            msg = (
                f"image {image} has architecture {arch!r}, "
                f"expected {expected_arch!r} for {expected_platform}"
            )
            raise _ImageError(msg)
        return expected_platform
    if not isinstance(arch, str) or arch not in set(SUPPORTED_PLATFORMS.values()):
        msg = f"unexpected image architecture {arch!r}"
        raise _ImageError(msg)
    return f"linux/{arch}"


def _validate_image_config(image: str, inspected: dict[str, object]) -> None:
    """Validate non-root `Config.User`, exact `Config.Entrypoint`, and empty `Config.Cmd`.

    Raises:
        _ImageError: If `Config`, `User`, `Entrypoint`, or `Cmd` violates policy.
    """
    config = inspected.get("Config")
    if not isinstance(config, dict):
        msg = f"missing Config mapping in docker image inspect for {image}"
        raise _ImageError(msg)

    user = config.get("User")
    if not _is_non_root_user(user):
        msg = f"image {image} must run as a non-root user, got Config.User={user!r}"
        raise _ImageError(msg)

    entrypoint = config.get("Entrypoint")
    if entrypoint != list(EXPECTED_ENTRYPOINT):
        msg = (
            f"image {image} entrypoint must be {list(EXPECTED_ENTRYPOINT)!r}, "
            f"got Config.Entrypoint={entrypoint!r}"
        )
        raise _ImageError(msg)

    cmd = config.get("Cmd")
    if cmd not in (None, []):
        msg = f"image {image} must not define a default Cmd, got Config.Cmd={cmd!r}"
        raise _ImageError(msg)


def _build_runtime_probe_script(expected_version: str, completion_marker: str) -> str:
    """Build the in-container Python probe checking UID/GID, flags, `/opt/venv` perms, and hygiene.

    Uses explicit conditionals rather than `assert` so `PYTHONOPTIMIZE=1` / `-O` cannot strip
    any check.

    Returns:
        Python probe script string executed inside the container.
    """
    return "\n".join(
        [
            "import importlib.util, os, shutil, sqlite3, stat, sys",
            "from pathlib import Path",
            "failures = []",
            "uid, euid = os.getuid(), os.geteuid()",
            "gid, egid = os.getgid(), os.getegid()",
            "if uid == 0 or euid == 0:",
            "    failures.append(f'running as root uid={uid} euid={euid}')",
            "if gid == 0 or egid == 0:",
            "    failures.append(f'running as root gid={gid} egid={egid}')",
            f"if sys.version_info[:2] != {EXPECTED_IMAGE_PYTHON!r}:",
            "    failures.append(f'unexpected Python {sys.version_info[:2]}')",
            f"if sqlite3.sqlite_version_info < {MINIMUM_IMAGE_SQLITE!r}:",
            "    failures.append(f'SQLite {sqlite3.sqlite_version} is too old for the ledger')",
            "if sys.flags.dont_write_bytecode != 1:",
            "    failures.append('PYTHONDONTWRITEBYTECODE not active')",
            "if sys.flags.no_user_site != 1:",
            "    failures.append('PYTHONNOUSERSITE not active')",
            "if sys.flags.safe_path is not True:",
            "    failures.append('PYTHONSAFEPATH not active')",
            "if os.environ.get('PYTHONUNBUFFERED') != '1':",
            "    failures.append('PYTHONUNBUFFERED not set to 1')",
            "venv_root = Path('/opt/venv')",
            "try:",
            "    import transect_firth",
            f"    if transect_firth.__version__ != {expected_version!r}:",
            "        failures.append(f'unexpected __version__={transect_firth.__version__!r}')",
            "    pkg_file = Path(transect_firth.__file__).resolve()",
            "    if not pkg_file.is_relative_to(venv_root):",
            "        failures.append(f'unexpected package path {pkg_file}')",
            "except Exception as exc:",
            "    failures.append(f'failed importing transect_firth: {exc}')",
            "try:",
            "    import duckdb",
            "except Exception as exc:",
            "    failures.append(f'failed importing duckdb: {exc}')",
            f"leaked_tools = [t for t in {FORBIDDEN_PATH_TOOLS!r} if shutil.which(t) is not None]",
            "if leaked_tools:",
            "    failures.append(f'forbidden tools on PATH: {leaked_tools}')",
            (
                f"leaked_mods = [m for m in {FORBIDDEN_IMAGE_MODULES!r} "
                "if importlib.util.find_spec(m) is not None]"
            ),
            "if leaked_mods:",
            "    failures.append(f'forbidden modules present in image: {leaked_mods}')",
            (
                f"present_paths = [p for p in {FORBIDDEN_IMAGE_PATHS!r} "
                "if Path(p).exists() or Path(p).is_symlink()]"
            ),
            "if present_paths:",
            "    failures.append(f'forbidden paths present in image: {present_paths}')",
            "sbom_dir = Path('/var/lib/db/sbom')",
            "if sbom_dir.is_dir():",
            (
                "    leaked_sbom = [p.name for p in sbom_dir.iterdir() "
                f"if p.name.startswith({FORBIDDEN_SBOM_PREFIXES!r})]"
            ),
            "    if leaked_sbom:",
            "        failures.append(f'forbidden SBOM entries in image: {leaked_sbom}')",
            "if not venv_root.is_dir():",
            "    failures.append('missing /opt/venv directory')",
            "else:",
            (
                "    leaked_venv = [str(p) for p in venv_root.rglob('*') "
                f"if p.name in {FORBIDDEN_VENV_FILENAMES!r} or p.name.startswith('activate')]"
            ),
            "    if leaked_venv:",
            "        failures.append(f'forbidden venv artifacts in image: {leaked_venv}')",
            "    writable_venv = []",
            "    for entry in (venv_root, *venv_root.rglob('*')):",
            "        st = entry.lstat()",
            "        if stat.S_ISLNK(st.st_mode):",
            "            continue",
            "        if st.st_uid != 0 or st.st_uid == euid or (st.st_mode & 0o022) != 0:",
            "            mode = oct(st.st_mode & 0o777)",
            "            writable_venv.append(f'{entry} (uid={st.st_uid} mode={mode})')",
            "    if writable_venv:",
            (
                "        failures.append("
                "f'/opt/venv entries modifiable by non-root: {writable_venv[:5]}')"
            ),
            "    probe_write = venv_root / '.smoke-write-probe'",
            "    try:",
            "        probe_write.open('x').close()",
            "    except OSError:",
            "        pass",
            "    else:",
            "        failures.append('runtime user was able to create a file inside /opt/venv')",
            "if failures:",
            "    sys.stderr.write('\\n'.join(failures) + '\\n')",
            "    raise SystemExit(1)",
            f"print({completion_marker!r})",
        ]
    )


def _resolve_expected_version(repo_root: Path, args: argparse.Namespace) -> str:
    """Resolve the expected `transect-firth` version from CLI args, wheel, or `pyproject.toml`.

    Returns:
        Non-empty expected version string.

    Raises:
        _ImageError: If arguments conflict or version cannot be read.
    """
    if args.expected_version is not None and args.wheel is not None:
        msg = "pass either --expected-version or --wheel, not both"
        raise _ImageError(msg)
    if args.expected_version is not None:
        expected = str(args.expected_version).strip()
        if not expected:
            msg = "--expected-version must be non-empty"
            raise _ImageError(msg)
        return expected
    if args.wheel is not None:
        return _read_wheel_version(args.wheel)
    return _read_project_version(repo_root)


def _check_version_output(
    base_run: list[str],
    image: str,
    expected_version: str,
    *,
    cwd: Path,
    env: dict[str, str],
) -> str:
    """Run `<image> --version` offline/read-only and verify exact version output.

    Returns:
        Expected version output line (`transect-firth <version>`).

    Raises:
        _ImageError: If execution fails, writes stderr, or prints a mismatched version.
    """
    version_proc = _run_capture([*base_run, image, "--version"], cwd=cwd, env=env)
    if version_proc.returncode != 0:
        raise _ImageError(_format_failure(f"docker run {image} --version", version_proc))
    if version_proc.stderr.strip():
        msg = f"unexpected stderr from {image} --version: {version_proc.stderr.strip()!r}"
        raise _ImageError(msg)

    expected_output = f"transect-firth {expected_version}"
    actual_output = version_proc.stdout.strip()
    if actual_output != expected_output:
        msg = f"version mismatch from {image}: expected {expected_output!r}, got {actual_output!r}"
        raise _ImageError(msg)
    return expected_output


def _check_help_output(
    base_run: list[str],
    image: str,
    *,
    cwd: Path,
    env: dict[str, str],
) -> None:
    """Run `<image> --help` offline/read-only and verify usage output.

    Raises:
        _ImageError: If execution fails, writes stderr, or omits expected CLI usage text.
    """
    help_proc = _run_capture([*base_run, image, "--help"], cwd=cwd, env=env)
    if help_proc.returncode != 0:
        raise _ImageError(_format_failure(f"docker run {image} --help", help_proc))
    if help_proc.stderr.strip():
        msg = f"unexpected stderr from {image} --help: {help_proc.stderr.strip()!r}"
        raise _ImageError(msg)
    if "transect-firth" not in help_proc.stdout or "--version" not in help_proc.stdout:
        msg = f"unexpected stdout from {image} --help: {help_proc.stdout.strip()!r}"
        raise _ImageError(msg)


def _check_module_version_output(
    base_run: list[str],
    image: str,
    expected_version: str,
    *,
    cwd: Path,
    env: dict[str, str],
) -> None:
    """Run `python -m transect_firth --version` in the container and verify exact version output.

    Raises:
        _ImageError: If execution fails, writes stderr, or prints a mismatched version.
    """
    proc = _run_capture(
        [
            *base_run,
            "--entrypoint",
            "/opt/venv/bin/python",
            image,
            "-m",
            "transect_firth",
            "--version",
        ],
        cwd=cwd,
        env=env,
    )
    if proc.returncode != 0:
        raise _ImageError(
            _format_failure(f"docker run {image} python -m transect_firth --version", proc),
        )
    if proc.stderr.strip():
        msg = (
            f"unexpected stderr from {image} python -m transect_firth --version: "
            f"{proc.stderr.strip()!r}"
        )
        raise _ImageError(msg)
    expected_output = f"transect-firth {expected_version}"
    actual_output = proc.stdout.strip()
    if actual_output != expected_output:
        msg = (
            f"python -m transect_firth version mismatch from {image}: "
            f"expected {expected_output!r}, got {actual_output!r}"
        )
        raise _ImageError(msg)


def _smoke_image(args: argparse.Namespace) -> None:
    """Smoke-test a built container image for metadata, version, non-root execution, and hygiene.

    Raises:
        _ImageError: If any inspect, CLI, or runtime probe check fails.
    """
    repo_root = Path(__file__).resolve().parent.parent
    expected_platform = _parse_single_platform(args.platform)
    expected_version = _resolve_expected_version(repo_root, args)
    docker_bin = _require_executable("docker")
    env = _clean_env()

    inspected = _load_image_inspect(docker_bin, args.image, cwd=repo_root, env=env)
    resolved_platform = _validate_image_platform(args.image, inspected, expected_platform)
    _validate_image_config(args.image, inspected)

    base_run = [
        docker_bin,
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--platform",
        resolved_platform,
    ]

    expected_output = _check_version_output(
        base_run,
        args.image,
        expected_version,
        cwd=repo_root,
        env=env,
    )
    _check_help_output(base_run, args.image, cwd=repo_root, env=env)
    _check_module_version_output(
        base_run,
        args.image,
        expected_version,
        cwd=repo_root,
        env=env,
    )

    marker = f"{COMPLETION_MARKER_PREFIX}:{secrets.token_hex(16)}"
    probe_script = _build_runtime_probe_script(expected_version, marker)
    probe_proc = _run_capture(
        [*base_run, "--entrypoint", "/opt/venv/bin/python", args.image, "-c", probe_script],
        cwd=repo_root,
        env=env,
    )
    if probe_proc.returncode != 0:
        raise _ImageError(_format_failure(f"runtime hygiene probe on {args.image}", probe_proc))
    if marker not in probe_proc.stdout.splitlines():
        msg = f"runtime hygiene probe on {args.image} exited without completion marker"
        raise _ImageError(msg)

    sys.stdout.write(
        f"container_image smoke: {args.image} ({resolved_platform}) verified {expected_output} "
        f"(non-root, Python {EXPECTED_IMAGE_PYTHON[0]}.{EXPECTED_IMAGE_PYTHON[1]}, read-only)\n"
    )


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build and smoke-test the transect-firth container image.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser = subparsers.add_parser(
        "build",
        help="Build the container image from the wheel and locked runtime dependencies.",
    )
    build_parser.add_argument(
        "--tag",
        action="append",
        default=None,
        help=f"Image tag to load (repeatable; default: {DEFAULT_IMAGE_TAG}).",
    )
    build_parser.add_argument(
        "--platform",
        default=None,
        help="Comma-separated OCI target platform(s): linux/amd64, linux/arm64 (default: host).",
    )
    build_parser.add_argument(
        "--wheel",
        type=Path,
        default=None,
        help="Pre-built wheel to install instead of building a fresh one into a temp dir.",
    )
    build_parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="Directory holding the single pre-built wheel to install.",
    )
    build_parser.add_argument(
        "--oci-layout",
        type=Path,
        default=None,
        help="Export an OCI layout tarball to this path instead of loading into Docker.",
    )
    build_parser.add_argument(
        "--iidfile",
        type=Path,
        default=None,
        help="Write the built image ID to this path.",
    )
    build_parser.add_argument(
        "--builder",
        default=None,
        help="Optional docker buildx builder instance name.",
    )
    build_parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable Docker build cache.",
    )

    smoke_parser = subparsers.add_parser(
        "smoke",
        help="Smoke-test a built container image for version, non-root user, and hygiene.",
    )
    smoke_parser.add_argument(
        "--image",
        default=DEFAULT_IMAGE_TAG,
        help=f"Image reference to smoke-test (default: {DEFAULT_IMAGE_TAG}).",
    )
    smoke_parser.add_argument(
        "--platform",
        default=None,
        help="Expected OCI platform (linux/amd64 or linux/arm64).",
    )
    smoke_parser.add_argument(
        "--expected-version",
        default=None,
        help="Expected package version (defaults to pyproject.toml [project].version).",
    )
    smoke_parser.add_argument(
        "--wheel",
        type=Path,
        default=None,
        help="Optional wheel whose METADATA Version defines the expected version.",
    )

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Dispatch `build` or `smoke` subcommand.

    Returns:
        Zero on success, or 1 on build/smoke failure.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.command == "build":
            _build_image(args)
        else:
            _smoke_image(args)
    except _ImageError as exc:
        return _fail(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
