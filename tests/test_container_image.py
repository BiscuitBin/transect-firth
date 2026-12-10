# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Contract and behavioural tests for Dockerfile, .dockerignore, and scripts/container_image.py."""

import json
import os
import re
import shlex
import shutil
import sys
import tomllib
from pathlib import Path

import anyio
import pytest

from git_helpers import ProcessResult, isolated_git_env

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "Dockerfile"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
JUSTFILE = REPO_ROOT / "Justfile"
PYPROJECT = REPO_ROOT / "pyproject.toml"
CONTAINER_SCRIPT = REPO_ROOT / "scripts" / "container_image.py"

FROM_RE = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(?P<ref>\S+)(?:\s+AS\s+(?P<stage>[A-Za-z0-9_.-]+))?\s*$",
    re.IGNORECASE,
)
PINNED_REF_RE = re.compile(
    r"^(?P<image>[^:@\s]+):(?P<tag>[^@\s]+)@sha256:(?P<digest>[0-9a-f]{64})$",
)
RECIPE_HEADER_RE = re.compile(r"^(?P<name>[A-Za-z0-9_-]+)(?:\s+[^:]*)?:")
EXPECTED_MIN_STAGES = 2


def _extract_recipe_block(justfile_text: str, recipe_name: str) -> str | None:
    """Extract one top-level Justfile recipe header and indented body, or `None` if absent.

    Returns:
        Full recipe text if found, otherwise `None`.
    """
    lines = justfile_text.splitlines()
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        match = RECIPE_HEADER_RE.match(line)
        if match is not None and match.group("name") == recipe_name:
            start_idx = idx
            break
    if start_idx is None:
        return None
    collected = [lines[start_idx]]
    for line in lines[start_idx + 1 :]:
        if line and not line[0].isspace():
            break
        collected.append(line)
    return "\n".join(collected)


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build an isolated subprocess environment free of foreign venv and git overrides.

    Returns:
        Sanitized environment dictionary for child processes.
    """
    env = isolated_git_env(extra, strip_virtual_env=True)
    for key in ("UV_PROJECT_ENVIRONMENT", "__PYVENV_LAUNCHER__"):
        env.pop(key, None)
    return env


def _write_fake_docker(
    directory: Path,
    body: str,
    *,
    name: str = "docker",
) -> Path:
    """Write an executable fake `docker` wrapper invoking Python with `body`.

    Returns:
        Path to the executable fake `docker` script.
    """
    directory.mkdir(parents=True, exist_ok=True)
    py_script = directory / f"{name}_impl.py"
    py_script.write_text(body, encoding="utf-8")
    launcher = directory / name
    launcher.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(py_script))} "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    return launcher


async def _run_container_script(
    *args: str,
    extra_env: dict[str, str] | None = None,
    cwd: Path = REPO_ROOT,
) -> ProcessResult:
    """Run `scripts/container_image.py` through anyio and return decoded output.

    Returns:
        Decoded process return code, stdout, and stderr.
    """
    proc = await anyio.run_process(
        [sys.executable, str(CONTAINER_SCRIPT), *args],
        cwd=cwd,
        env=_clean_env(extra_env),
        check=False,
    )
    return ProcessResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


def _parse_from_stages(dockerfile_text: str) -> list[tuple[int, str, str | None, str]]:
    """Parse every `FROM` instruction in `dockerfile_text` with its preceding comment line.

    Returns:
        List of `(line_no, image_ref, stage_name, prev_line)` tuples.
    """
    lines = dockerfile_text.splitlines()
    stages: list[tuple[int, str, str | None, str]] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = FROM_RE.match(line)
        if match is None:
            continue
        prev = lines[idx - 1].strip() if idx > 0 else ""
        stages.append((idx + 1, match.group("ref"), match.group("stage"), prev))
    return stages


def test_dockerfile_meets_multi_stage_wolfi_pinning_and_nonroot_contract() -> None:
    """`Dockerfile` pins every stage by digest+tag, uses Wolfi Python 3.15, and runs non-root."""
    assert DOCKERFILE.is_file(), f"missing {DOCKERFILE}"
    assert DOCKERIGNORE.is_file(), f"missing {DOCKERIGNORE}"
    assert "*" in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()

    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "\r" not in text
    assert text.endswith("\n")

    stages = _parse_from_stages(text)
    assert len(stages) >= EXPECTED_MIN_STAGES, f"expected multi-stage Dockerfile, got {stages!r}"

    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    expected_uv = str(pyproject["tool"]["uv"]["required-version"]).removeprefix("==").strip()

    wolfi_digests: set[str] = set()
    uv_stage_tags: list[str] = []
    stage_names = [stage for _, _, stage, _ in stages]
    assert "builder" in stage_names
    assert stages[-1][2] == "runtime"

    for line_no, ref, stage, prev_line in stages:
        pin = PINNED_REF_RE.match(ref)
        assert pin is not None, f"Dockerfile:{line_no} FROM {ref!r} must pin :tag@sha256:<64-hex>"
        image = pin.group("image")
        tag = pin.group("tag")
        assert prev_line.startswith("#"), (
            f"Dockerfile:{line_no} FROM {ref!r} must have an adjacent '# ...' tag comment"
        )
        assert tag in prev_line, (
            f"Dockerfile:{line_no} comment {prev_line!r} must name tag {tag!r}"
        )
        if stage in {"builder", "runtime"}:
            assert image == "cgr.dev/chainguard/wolfi-base"
            assert tag == "latest"
            wolfi_digests.add(pin.group("digest"))
        elif image == "ghcr.io/astral-sh/uv":
            uv_stage_tags.append(tag)

    assert len(wolfi_digests) == 1, (
        "builder and runtime stages must pin the same wolfi-base digest"
    )
    assert uv_stage_tags == [expected_uv], (
        f"Dockerfile uv stage tag {uv_stage_tags!r} must match pyproject.toml {expected_uv!r}"
    )

    # Final runtime stage assertions.
    runtime_start = next(line_no for line_no, _, stage, _ in stages if stage == "runtime")
    runtime_section = "\n".join(text.splitlines()[runtime_start:])
    assert "python-3.15-base" in runtime_section
    assert "COPY --from=builder /opt/venv /opt/venv" in runtime_section
    copy_pos = runtime_section.index("COPY --from=builder /opt/venv /opt/venv")
    label_pos = runtime_section.index("LABEL ")
    assert copy_pos < label_pos, (
        "LABEL must appear after COPY --from=builder so release labels do not bust apk cache"
    )
    for label_key in (
        "org.opencontainers.image.title=",
        "org.opencontainers.image.description=",
        "org.opencontainers.image.authors=",
        "org.opencontainers.image.vendor=",
        "org.opencontainers.image.url=",
        "org.opencontainers.image.source=",
        "org.opencontainers.image.licenses=",
    ):
        assert label_key in runtime_section
    assert "USER 65532:65532" in runtime_section
    assert 'ENTRYPOINT ["/opt/venv/bin/transect-firth"]' in runtime_section
    for forbidden in ("COPY . ", "COPY src", "COPY tests", "COPY .scratch", "COPY pyproject.toml"):
        assert forbidden not in text


def test_justfile_exposes_image_and_image_smoke_outside_check() -> None:
    """`Justfile` defines `image` and `image-smoke` and keeps both out of offline `check`."""
    text = JUSTFILE.read_text(encoding="utf-8")
    image_block = _extract_recipe_block(text, "image")
    smoke_block = _extract_recipe_block(text, "image-smoke")
    check_block = _extract_recipe_block(text, "check")

    assert image_block is not None, "Justfile must define 'image'"
    assert smoke_block is not None, "Justfile must define 'image-smoke'"
    assert check_block is not None, "Justfile must define 'check'"
    assert "scripts/container_image.py build" in image_block
    assert "scripts/container_image.py smoke" in smoke_block
    assert "image" not in check_block
    assert "image-smoke" not in check_block


@pytest.mark.anyio
async def test_build_stages_only_wheel_and_locked_requirements_and_never_pushes(
    tmp_path: Path,
) -> None:
    """`build` stages only the wheel and `uv export` output, passes buildx args, never pushes."""
    record_file = tmp_path / "docker_build_record.json"
    fake_docker = _write_fake_docker(
        tmp_path / "bin",
        f"""
import json, sys
from pathlib import Path

args = sys.argv[1:]
context = Path(args[-1])
files = sorted(p.relative_to(context).as_posix() for p in context.rglob("*") if p.is_file())
reqs = (context / "requirements.txt").read_text(encoding="utf-8")
Path({str(record_file)!r}).write_text(
    json.dumps({{"args": args, "files": files, "requirements": reqs}}),
    encoding="utf-8",
)
""",
    )
    prebuilt_wheel = tmp_path / "prebuilt" / "transect_firth-0.0.0-py3-none-any.whl"
    prebuilt_wheel.parent.mkdir(parents=True)
    prebuilt_wheel.write_bytes(b"fake-wheel-bytes")

    result = await _run_container_script(
        "build",
        "--platform",
        "linux/amd64",
        "--wheel",
        str(prebuilt_wheel),
        "--tag",
        "transect-firth:test",
        extra_env={
            "PATH": f"{fake_docker.parent}{os.pathsep}{os.environ.get('PATH', '')}",
            "UV_OFFLINE": "1",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr

    recorded: dict[str, object] = json.loads(record_file.read_text(encoding="utf-8"))
    args = recorded["args"]
    assert isinstance(args, list)
    assert args[:2] == ["buildx", "build"]
    assert "--push" not in args
    assert "--load" in args
    assert "--platform" in args
    assert args[args.index("--platform") + 1] == "linux/amd64"
    assert "--tag" in args
    assert args[args.index("--tag") + 1] == "transect-firth:test"
    assert "--build-arg" in args
    assert args[args.index("--build-arg") + 1] == f"WHEEL_FILENAME={prebuilt_wheel.name}"
    assert "--file" in args
    actual_df = await anyio.Path(str(args[args.index("--file") + 1])).resolve()
    expected_df = await anyio.Path(DOCKERFILE).resolve()
    assert actual_df == expected_df
    assert recorded["files"] == ["requirements.txt", prebuilt_wheel.name]
    assert "uv export" in str(recorded["requirements"])


@pytest.mark.anyio
async def test_build_supports_multi_platform_oci_layout_and_rejects_bad_inputs(
    tmp_path: Path,
) -> None:
    """Multi-platform OCI layout export forwards explicit tags; bad inputs fail cleanly."""
    record_file = tmp_path / "oci_record.json"
    fake_docker = _write_fake_docker(
        tmp_path / "bin",
        f"""
import json, sys
from pathlib import Path

Path({str(record_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
""",
    )
    env = {
        "PATH": f"{fake_docker.parent}{os.pathsep}{os.environ.get('PATH', '')}",
        "UV_OFFLINE": "1",
    }

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    wheel = dist_dir / "transect_firth-0.0.0-py3-none-any.whl"
    wheel.write_bytes(b"fake-wheel")
    oci_dest = tmp_path / "out" / "image.tar"

    ok = await _run_container_script(
        "build",
        "--platform",
        "linux/amd64,linux/arm64",
        "--dist-dir",
        str(dist_dir),
        "--oci-layout",
        str(oci_dest),
        "--tag",
        "ghcr.io/biscuitbin/transect-firth:0.0.0",
        "--no-cache",
        extra_env=env,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    recorded_args: list[str] = json.loads(record_file.read_text(encoding="utf-8"))
    assert "--push" not in recorded_args
    assert "--load" not in recorded_args
    assert "--no-cache" in recorded_args
    assert "--tag" in recorded_args
    assert recorded_args[recorded_args.index("--tag") + 1] == (
        "ghcr.io/biscuitbin/transect-firth:0.0.0"
    )
    assert f"type=oci,dest={oci_dest}" in recorded_args
    assert recorded_args[recorded_args.index("--platform") + 1] == "linux/amd64,linux/arm64"

    # Unsupported platform is rejected.
    bad_plat = await _run_container_script(
        "build",
        "--platform",
        "windows/amd64",
        "--wheel",
        str(wheel),
        extra_env=env,
    )
    assert bad_plat.returncode != 0
    assert "unsupported platform" in bad_plat.stderr.lower()

    # Multiple wheels in --dist-dir are rejected.
    (dist_dir / "transect_firth-0.0.1-py3-none-any.whl").write_bytes(b"extra-wheel")
    two_wheels = await _run_container_script(
        "build",
        "--dist-dir",
        str(dist_dir),
        extra_env=env,
    )
    assert two_wheels.returncode != 0
    assert "expected one wheel" in two_wheels.stderr.lower()


def _make_fake_smoke_docker(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    """Create a scenario-driven fake `docker` binary and call log for `smoke` tests.

    Returns:
        Tuple of `(scenario_file, calls_file, env)` for driving `_run_container_script`.
    """
    scenario_file = tmp_path / "scenario.json"
    calls_file = tmp_path / "docker_calls.jsonl"
    fake_docker = _write_fake_docker(
        tmp_path / "bin",
        f"""
import json, re, sys
from pathlib import Path

scenario = json.loads(Path({str(scenario_file)!r}).read_text(encoding="utf-8"))
args = sys.argv[1:]
with Path({str(calls_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if args[:2] == ["image", "inspect"]:
    if scenario.get("inspect_rc", 0) != 0:
        sys.stderr.write("Error: No such image\\n")
        sys.exit(scenario["inspect_rc"])
    print(json.dumps(scenario["inspect"]))
    sys.exit(0)
if args[:1] == ["run"]:
    if "--entrypoint" in args:
        if "-m" in args:
            sys.stdout.write(scenario.get("module_stdout", scenario.get("version_stdout", "")))
            sys.stderr.write(scenario.get("module_stderr", ""))
            sys.exit(scenario.get("module_rc", 0))
        rc = scenario.get("probe_rc", 0)
        if rc != 0:
            sys.stderr.write(scenario.get("probe_stderr", "probe failed\\n"))
            sys.exit(rc)
        script = args[-1]
        match = re.search(r"__IMAGE_SMOKE_COMPLETE__:[0-9a-f]+", script)
        assert match is not None, script
        print(scenario.get("probe_stdout", match.group(0)))
        sys.exit(0)
    if args[-1] == "--version":
        sys.stdout.write(scenario.get("version_stdout", ""))
        sys.stderr.write(scenario.get("version_stderr", ""))
        sys.exit(scenario.get("version_rc", 0))
    if args[-1] == "--help":
        sys.stdout.write(
            scenario.get("help_stdout", "usage: transect-firth [-h] [--version]\\n"),
        )
        sys.stderr.write(scenario.get("help_stderr", ""))
        sys.exit(scenario.get("help_rc", 0))
sys.stderr.write(f"unexpected docker args: {{args!r}}\\n")
sys.exit(2)
""",
    )
    env = {"PATH": f"{fake_docker.parent}{os.pathsep}{os.environ.get('PATH', '')}"}
    return scenario_file, calls_file, env


def _base_smoke_inspect() -> tuple[dict[str, object], dict[str, object]]:
    """Return healthy `(base_config, base_inspect)` mappings for fake `docker image inspect`.

    Returns:
        Tuple of `(config_dict, inspect_dict)`.
    """
    base_config: dict[str, object] = {
        "User": "65532:65532",
        "Entrypoint": ["/opt/venv/bin/transect-firth"],
        "Cmd": None,
    }
    base_inspect: dict[str, object] = {
        "Os": "linux",
        "Architecture": "amd64",
        "Config": base_config,
    }
    return base_config, base_inspect


@pytest.mark.anyio
async def test_smoke_validates_image_metadata_platform_user_entrypoint_and_cmd(
    tmp_path: Path,
) -> None:
    """`smoke` derives `--platform` from inspect and rejects bad User, Entrypoint, Cmd, or arch."""
    scenario_file, calls_file, env = _make_fake_smoke_docker(tmp_path)
    base_config, base_inspect = _base_smoke_inspect()

    # 1. Healthy image passes and derives --platform from inspect when omitted.
    scenario_file.write_text(
        json.dumps({"inspect": base_inspect, "version_stdout": "transect-firth 0.0.0\n"}),
        encoding="utf-8",
    )
    ok = await _run_container_script("smoke", "--image", "transect-firth:local", extra_env=env)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "transect-firth 0.0.0" in ok.stdout
    run_calls = [
        json.loads(line)
        for line in calls_file.read_text(encoding="utf-8").splitlines()
        if json.loads(line)[:1] == ["run"]
    ]
    assert run_calls
    for run_call in run_calls:
        assert "--platform" in run_call
        assert run_call[run_call.index("--platform") + 1] == "linux/amd64"

    # 2. Root user in image config fails.
    for bad_user in ("", "0", "0:0", "root", "root:65532", "65532:0"):
        root_inspect: dict[str, object] = {
            **base_inspect,
            "Config": {**base_config, "User": bad_user},
        }
        scenario_file.write_text(
            json.dumps({"inspect": root_inspect, "version_stdout": "transect-firth 0.0.0\n"}),
            encoding="utf-8",
        )
        res = await _run_container_script(
            "smoke",
            "--image",
            "transect-firth:local",
            extra_env=env,
        )
        assert res.returncode != 0, f"expected non-root failure for User={bad_user!r}"
        assert "non-root" in res.stderr.lower()

    # 3. Wrong entrypoint path or extra args fail.
    for bad_entrypoint in (
        ["/bin/sh"],
        ["/usr/local/bin/transect-firth"],
        ["/opt/venv/bin/transect-firth", "--extra"],
    ):
        bad_ep_inspect: dict[str, object] = {
            **base_inspect,
            "Config": {**base_config, "Entrypoint": bad_entrypoint},
        }
        scenario_file.write_text(
            json.dumps({"inspect": bad_ep_inspect, "version_stdout": "transect-firth 0.0.0\n"}),
            encoding="utf-8",
        )
        bad_ep = await _run_container_script(
            "smoke",
            "--image",
            "transect-firth:local",
            extra_env=env,
        )
        assert bad_ep.returncode != 0, f"expected failure for Entrypoint={bad_entrypoint!r}"
        assert "entrypoint" in bad_ep.stderr.lower()

    # 4. Non-empty Cmd fails.
    bad_cmd_inspect: dict[str, object] = {
        **base_inspect,
        "Config": {**base_config, "Cmd": ["--help"]},
    }
    scenario_file.write_text(
        json.dumps({"inspect": bad_cmd_inspect, "version_stdout": "transect-firth 0.0.0\n"}),
        encoding="utf-8",
    )
    bad_cmd = await _run_container_script(
        "smoke",
        "--image",
        "transect-firth:local",
        extra_env=env,
    )
    assert bad_cmd.returncode != 0
    assert "cmd" in bad_cmd.stderr.lower()

    # 5. Platform architecture mismatch fails.
    scenario_file.write_text(
        json.dumps({"inspect": base_inspect, "version_stdout": "transect-firth 0.0.0\n"}),
        encoding="utf-8",
    )
    bad_arch = await _run_container_script(
        "smoke",
        "--image",
        "transect-firth:local",
        "--platform",
        "linux/arm64",
        extra_env=env,
    )
    assert bad_arch.returncode != 0
    assert "arm64" in bad_arch.stderr.lower()


@pytest.mark.anyio
async def test_smoke_fails_on_version_help_module_or_probe_mismatch(tmp_path: Path) -> None:
    """`smoke` rejects mismatched `--version`, broken `--help`, bad `python -m`, or bad probe."""
    scenario_file, _, env = _make_fake_smoke_docker(tmp_path)
    _, base_inspect = _base_smoke_inspect()

    # 1. Version mismatch fails cleanly.
    scenario_file.write_text(
        json.dumps({"inspect": base_inspect, "version_stdout": "transect-firth 9.9.9\n"}),
        encoding="utf-8",
    )
    bad_ver = await _run_container_script(
        "smoke",
        "--image",
        "transect-firth:local",
        "--platform",
        "linux/amd64",
        extra_env=env,
    )
    assert bad_ver.returncode != 0
    assert "0.0.0" in bad_ver.stderr
    assert "9.9.9" in bad_ver.stderr

    # 2. Broken --help fails.
    scenario_file.write_text(
        json.dumps(
            {
                "inspect": base_inspect,
                "version_stdout": "transect-firth 0.0.0\n",
                "help_stdout": "unrelated output\n",
            },
        ),
        encoding="utf-8",
    )
    bad_help = await _run_container_script(
        "smoke",
        "--image",
        "transect-firth:local",
        extra_env=env,
    )
    assert bad_help.returncode != 0
    assert "--help" in bad_help.stderr

    # 3. Mismatched python -m transect_firth --version fails.
    scenario_file.write_text(
        json.dumps(
            {
                "inspect": base_inspect,
                "version_stdout": "transect-firth 0.0.0\n",
                "module_stdout": "transect-firth 9.9.9\n",
            },
        ),
        encoding="utf-8",
    )
    bad_mod = await _run_container_script(
        "smoke",
        "--image",
        "transect-firth:local",
        extra_env=env,
    )
    assert bad_mod.returncode != 0
    assert "transect_firth" in bad_mod.stderr

    # 4. Probe without completion marker (simulated early exit) fails.
    scenario_file.write_text(
        json.dumps(
            {
                "inspect": base_inspect,
                "version_stdout": "transect-firth 0.0.0\n",
                "probe_stdout": "",
            },
        ),
        encoding="utf-8",
    )
    bad_probe = await _run_container_script(
        "smoke",
        "--image",
        "transect-firth:local",
        extra_env=env,
    )
    assert bad_probe.returncode != 0
    assert "completion marker" in bad_probe.stderr.lower()


@pytest.mark.anyio
async def test_build_default_mode_builds_fresh_wheel_without_touching_worktree(
    tmp_path: Path,
) -> None:
    """Default `build` builds a fresh wheel into a temp dir and ignores stale `dist/`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("pyproject.toml", "uv.lock", "README.md", "LICENSE", ".gitignore", "Dockerfile"):
        if (REPO_ROOT / name).is_file():
            shutil.copy2(REPO_ROOT / name, repo / name)
    shutil.copytree(REPO_ROOT / "src", repo / "src")
    shutil.copytree(REPO_ROOT / "scripts", repo / "scripts")
    stale_dist = repo / "dist"
    stale_dist.mkdir()
    (stale_dist / "transect_firth-9.9.9-py3-none-any.whl").write_bytes(b"stale")

    record_file = tmp_path / "default_build.json"
    fake_docker = _write_fake_docker(
        tmp_path / "bin",
        f"""
import json, sys
from pathlib import Path

args = sys.argv[1:]
context = Path(args[-1])
files = sorted(p.relative_to(context).as_posix() for p in context.rglob("*") if p.is_file())
Path({str(record_file)!r}).write_text(
    json.dumps({{"args": args, "files": files}}),
    encoding="utf-8",
)
""",
    )
    proc = await anyio.run_process(
        [sys.executable, str(repo / "scripts" / "container_image.py"), "build"],
        cwd=repo,
        env=_clean_env(
            {
                "PATH": f"{fake_docker.parent}{os.pathsep}{os.environ.get('PATH', '')}",
                "UV_OFFLINE": "1",
            },
        ),
        check=False,
    )
    assert proc.returncode == 0, proc.stdout.decode() + proc.stderr.decode()
    recorded: dict[str, object] = json.loads(record_file.read_text(encoding="utf-8"))
    assert recorded["files"] == ["requirements.txt", "transect_firth-0.0.0-py3-none-any.whl"]
