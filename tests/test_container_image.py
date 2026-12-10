# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Contract and behavioural tests for Dockerfile, .dockerignore, and scripts/container_image.py."""

import csv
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

SYNTAX_DIRECTIVE_RE = re.compile(r"^\s*#\s*syntax\s*=\s*(?P<ref>\S+)", re.IGNORECASE)
FROM_RE = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(?P<ref>\S+)(?:\s+AS\s+(?P<stage>[A-Za-z0-9_.-]+))?\s*$",
    re.IGNORECASE,
)
COPY_INSTRUCTION_RE = re.compile(r"^\s*COPY\s+(?P<rest>.+)$", re.IGNORECASE)
RUN_INSTRUCTION_RE = re.compile(r"^\s*RUN\s+(?P<rest>.+)$", re.IGNORECASE)
COPY_FROM_FLAG_RE = re.compile(r"--from=(?P<source>[^\s]+)", re.IGNORECASE)
RUN_MOUNT_FLAG_RE = re.compile(r"--mount=(?P<spec>[^\s]+)", re.IGNORECASE)
PINNED_REF_RE = re.compile(
    r"^(?P<image>[^:@\s]+):(?P<tag>[^@\s]+)@sha256:(?P<digest>[0-9a-f]{64})$",
)
RECIPE_HEADER_RE = re.compile(r"^(?P<name>[A-Za-z0-9_-]+)(?:\s+[^:]*)?:")
EXPECTED_MIN_STAGES = 2
EXPECTED_OCI_CSV_FIELDS = 2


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


def _logical_dockerfile_instructions(dockerfile_text: str) -> list[tuple[int, str, str]]:
    """Collapse Dockerfile line continuations into `(start_line, instruction, prev_line)` tuples.

    Returns:
        List of logical non-comment instructions with their starting 1-indexed line number
        and the immediately preceding raw line.
    """
    raw_lines = dockerfile_text.splitlines()
    instructions: list[tuple[int, str, str]] = []
    idx = 0
    while idx < len(raw_lines):
        stripped = raw_lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        start_line = idx + 1
        prev_line = raw_lines[idx - 1].strip() if idx > 0 else ""
        parts = [stripped]
        while parts[-1].endswith("\\") and idx + 1 < len(raw_lines):
            parts[-1] = parts[-1][:-1].rstrip()
            idx += 1
            next_stripped = raw_lines[idx].strip()
            if next_stripped and not next_stripped.startswith("#"):
                parts.append(next_stripped)
        instructions.append((start_line, " ".join(parts), prev_line))
        idx += 1
    return instructions


def _validate_syntax_directives(dockerfile_text: str) -> list[str]:
    """Reject any floating or unpinned `# syntax=` Dockerfile frontend directive.

    Returns:
        List of validation error messages.
    """
    errors: list[str] = []
    for line_no, raw_line in enumerate(dockerfile_text.splitlines(), start=1):
        match = SYNTAX_DIRECTIVE_RE.match(raw_line)
        if match is None:
            continue
        ref = match.group("ref").strip("\"'")
        if PINNED_REF_RE.match(ref) is None:
            errors.append(
                f"Dockerfile:{line_no} syntax directive {ref!r} must pin :tag@sha256:<64-hex>",
            )
    return errors


def _validate_copy_and_mount_sources(
    line_no: int,
    instruction: str,
    declared_stages: set[str],
) -> list[str]:
    """Ensure `COPY --from=` and `RUN --mount=...from=` reference only declared stage aliases.

    Returns:
        List of validation error messages.
    """
    errors: list[str] = []
    copy_match = COPY_INSTRUCTION_RE.match(instruction)
    if copy_match is not None:
        for flag_match in COPY_FROM_FLAG_RE.finditer(copy_match.group("rest")):
            source = flag_match.group("source").strip("\"'")
            if source.lower() not in declared_stages:
                errors.append(
                    f"Dockerfile:{line_no} COPY --from={source!r} must reference a declared "
                    f"digest-pinned stage alias (known: {sorted(declared_stages)!r})",
                )
    run_match = RUN_INSTRUCTION_RE.match(instruction)
    if run_match is not None:
        for mount_match in RUN_MOUNT_FLAG_RE.finditer(run_match.group("rest")):
            spec = mount_match.group("spec")
            for field in next(csv.reader([spec])):
                key, sep, value = field.partition("=")
                if sep and key.strip().lower() == "from":
                    source = value.strip("\"'")
                    if source.lower() not in declared_stages:
                        errors.append(
                            f"Dockerfile:{line_no} RUN --mount from={source!r} must reference "
                            f"a declared stage alias (known: {sorted(declared_stages)!r})",
                        )
    return errors


def _validate_runtime_stage(
    dockerfile_text: str,
    runtime_start: int,
) -> list[str]:
    """Validate runtime stage Python 3.15, apk cleanup, `/opt/venv` copy, labels, and user.

    Returns:
        List of validation error messages for the final `runtime` stage.
    """
    errors: list[str] = []
    runtime_section = "\n".join(dockerfile_text.splitlines()[runtime_start:])
    required_snippets = (
        ("python-3.15-base", "runtime stage must install python-3.15-base"),
        (
            "COPY --from=builder --chown=0:0 /opt/venv /opt/venv",
            "runtime stage must copy /opt/venv from builder owned by root (0:0)",
        ),
        ("/usr/bin/apk", "runtime stage must remove apk binary"),
        ("/lib/apk", "runtime stage must remove apk database"),
        ("/var/lib/db/sbom/py3-pip-wheel-*.spdx.json", "runtime stage must remove pip SBOM"),
        ("USER 65532:65532", "runtime stage must run as non-root 65532:65532"),
        ('ENTRYPOINT ["/opt/venv/bin/transect-firth"]', "runtime stage must set entrypoint"),
    )
    for snippet, message in required_snippets:
        if snippet not in runtime_section:
            errors.append(message)
    if "COPY --from=builder --chown=0:0 /opt/venv /opt/venv" in runtime_section and (
        "LABEL " in runtime_section
    ):
        copy_pos = runtime_section.index("COPY --from=builder --chown=0:0 /opt/venv /opt/venv")
        label_pos = runtime_section.index("LABEL ")
        if copy_pos >= label_pos:
            errors.append("LABEL must appear after COPY --from=builder so apk cache stays shared")
    required_labels = (
        "org.opencontainers.image.title=",
        "org.opencontainers.image.description=",
        "org.opencontainers.image.authors=",
        "org.opencontainers.image.vendor=",
        "org.opencontainers.image.url=",
        "org.opencontainers.image.source=",
        "org.opencontainers.image.licenses=",
    )
    errors.extend(
        f"runtime stage missing OCI label {label_key!r}"
        for label_key in required_labels
        if label_key not in runtime_section
    )
    if "chmod -R go-w /opt/venv" not in dockerfile_text:
        errors.append("builder stage must strip group/other write permissions from /opt/venv")
    forbidden_copies = (
        "COPY . ",
        "COPY src",
        "COPY tests",
        "COPY .scratch",
        "COPY pyproject.toml",
    )
    errors.extend(
        f"Dockerfile must not copy repo tree ({forbidden!r})"
        for forbidden in forbidden_copies
        if forbidden in dockerfile_text
    )
    return errors


def _validate_from_instruction(
    line_no: int,
    ref: str,
    stage: str | None,
    prev_line: str,
) -> tuple[list[str], str | None, str | None]:
    """Validate one `FROM` instruction's digest pin and adjacent `# tag` comment.

    Returns:
        Tuple of `(errors, wolfi_digest_or_none, uv_tag_or_none)`.
    """
    pin = PINNED_REF_RE.match(ref)
    if pin is None:
        return ([f"Dockerfile:{line_no} FROM {ref!r} must pin :tag@sha256:<64-hex>"], None, None)

    errors: list[str] = []
    image, tag = pin.group("image"), pin.group("tag")
    if not prev_line.startswith("#") or tag not in prev_line:
        errors.append(f"Dockerfile:{line_no} FROM {ref!r} requires adjacent '# ... {tag}'")

    wolfi_digest: str | None = None
    uv_tag: str | None = None
    if stage in {"builder", "runtime"}:
        if image != "cgr.dev/chainguard/wolfi-base" or tag != "latest":
            errors.append(f"stage {stage!r} must use wolfi-base:latest")
        wolfi_digest = pin.group("digest")
    elif image == "ghcr.io/astral-sh/uv":
        uv_tag = tag
    return (errors, wolfi_digest, uv_tag)


def _validate_dockerfile_text(dockerfile_text: str, expected_uv: str) -> list[str]:
    """Validate all Ticket 13 digest-pinning, stage-alias, and runtime Dockerfile invariants.

    Returns:
        List of validation error messages (empty when valid).
    """
    errors: list[str] = []
    if "\r" in dockerfile_text:
        errors.append("Dockerfile must use LF line endings")
    if not dockerfile_text.endswith("\n"):
        errors.append("Dockerfile must end with a trailing newline")
    errors.extend(_validate_syntax_directives(dockerfile_text))

    declared_stages: set[str] = set()
    stages: list[tuple[int, str, str | None]] = []
    wolfi_digests: set[str] = set()
    uv_stage_tags: list[str] = []

    for line_no, instruction, prev_line in _logical_dockerfile_instructions(dockerfile_text):
        from_match = FROM_RE.match(instruction)
        if from_match is None:
            errors.extend(_validate_copy_and_mount_sources(line_no, instruction, declared_stages))
            continue
        ref, stage = from_match.group("ref"), from_match.group("stage")
        stages.append((line_no, ref, stage))
        from_errors, wolfi_digest, uv_tag = _validate_from_instruction(
            line_no,
            ref,
            stage,
            prev_line,
        )
        errors.extend(from_errors)
        if wolfi_digest is not None:
            wolfi_digests.add(wolfi_digest)
        if uv_tag is not None:
            uv_stage_tags.append(uv_tag)
        if stage is not None:
            declared_stages.add(stage.lower())

    stage_checks = (
        (
            len(stages) >= EXPECTED_MIN_STAGES,
            f"expected multi-stage Dockerfile, got {len(stages)} stage(s)",
        ),
        ("builder" in {stage for _, _, stage in stages}, "Dockerfile must define a 'builder'"),
        (bool(stages) and stages[-1][2] == "runtime", "Dockerfile final stage must be 'runtime'"),
        (
            len(wolfi_digests) == 1,
            "builder and runtime stages must pin the same wolfi-base digest",
        ),
        (
            uv_stage_tags == [expected_uv],
            f"Dockerfile uv stage tag {uv_stage_tags!r} must match pyproject.toml {expected_uv!r}",
        ),
    )
    errors.extend(msg for ok, msg in stage_checks if not ok)

    runtime_lines = [line_no for line_no, _, stage in stages if stage == "runtime"]
    if runtime_lines:
        errors.extend(_validate_runtime_stage(dockerfile_text, runtime_lines[-1]))
    return errors


def test_dockerfile_meets_multi_stage_wolfi_pinning_and_nonroot_contract() -> None:
    """`Dockerfile` pins every stage/syntax/copy source, uses Wolfi Python 3.15, runs non-root."""
    assert DOCKERFILE.is_file(), f"missing {DOCKERFILE}"
    assert DOCKERIGNORE.is_file(), f"missing {DOCKERIGNORE}"
    assert "*" in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()

    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    expected_uv = str(pyproject["tool"]["uv"]["required-version"]).removeprefix("==").strip()
    errors = _validate_dockerfile_text(DOCKERFILE.read_text(encoding="utf-8"), expected_uv)
    assert errors == [], "\n".join(errors)


def test_dockerfile_validator_rejects_unpinned_syntax_copy_from_and_mounts() -> None:
    """Negative controls prove floating `# syntax=`, external `COPY --from`, and mounts fail."""
    healthy = DOCKERFILE.read_text(encoding="utf-8")
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    expected_uv = str(pyproject["tool"]["uv"]["required-version"]).removeprefix("==").strip()
    assert _validate_dockerfile_text(healthy, expected_uv) == []

    # Digest-pinned syntax directive is allowed.
    pinned_syntax = f"# syntax=docker/dockerfile:1.10@sha256:{'a' * 64}\n{healthy}"
    assert _validate_dockerfile_text(pinned_syntax, expected_uv) == []

    unpinned_runtime = re.sub(r"@sha256:[0-9a-f]{64}(\s+AS\s+runtime)", r"\1", healthy)
    bad_cases: list[tuple[str, str, str]] = [
        (
            "floating-syntax",
            f"# syntax=docker/dockerfile:1\n{healthy}",
            "syntax directive",
        ),
        (
            "tag-only-copy-from",
            healthy.replace(
                "COPY --from=uv /uv /usr/local/bin/uv",
                "COPY --from=alpine:latest /etc/os-release /etc/os-release",
            ),
            "COPY --from='alpine:latest'",
        ),
        (
            "external-uv-copy-from",
            healthy.replace(
                "COPY --from=uv /uv /usr/local/bin/uv",
                f"COPY --from=ghcr.io/astral-sh/uv:{expected_uv} /uv /usr/local/bin/uv",
            ),
            "COPY --from=",
        ),
        (
            "numeric-copy-from",
            healthy.replace(
                "COPY --from=uv /uv /usr/local/bin/uv",
                "COPY --from=0 /uv /usr/local/bin/uv",
            ),
            "COPY --from='0'",
        ),
        (
            "undeclared-stage-copy-from",
            healthy.replace(
                "COPY --from=uv /uv /usr/local/bin/uv",
                "COPY --from=runtime /uv /usr/local/bin/uv",
            ),
            "COPY --from='runtime'",
        ),
        (
            "unpinned-run-mount-from",
            healthy + "RUN --mount=type=bind,from=alpine:latest,source=/,target=/mnt true\n",
            "RUN --mount from='alpine:latest'",
        ),
        (
            "unpinned-from-tag",
            unpinned_runtime,
            "must pin :tag@sha256:",
        ),
    ]
    for label, mutated, expected_substring in bad_cases:
        errs = _validate_dockerfile_text(mutated, expected_uv)
        assert errs, f"negative control {label!r} unexpectedly passed validation"
        assert any(expected_substring in err for err in errs), (
            f"negative control {label!r} errors {errs!r} missing {expected_substring!r}"
        )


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
async def test_build_supports_multi_platform_oci_layout_and_blocks_option_injection(
    tmp_path: Path,
) -> None:
    """OCI export forwards tags, moves archive safely, and resists comma/quote injection."""
    record_file = tmp_path / "oci_record.json"
    fake_docker = _write_fake_docker(
        tmp_path / "bin",
        f"""
import csv, json, sys
from pathlib import Path

args = sys.argv[1:]
Path({str(record_file)!r}).write_text(json.dumps(args), encoding="utf-8")
if "--output" in args:
    spec = args[args.index("--output") + 1]
    fields = next(csv.reader([spec]))
    dest = next(f.split("=", 1)[1] for f in fields if f.startswith("dest="))
    Path(dest).write_bytes(b"fake-oci-tarball")
""",
    )
    comma_tmpdir = tmp_path / "tmp,type=registry,push=true"
    comma_tmpdir.mkdir()
    env = {
        "PATH": f"{fake_docker.parent}{os.pathsep}{os.environ.get('PATH', '')}",
        "UV_OFFLINE": "1",
        "TMPDIR": str(comma_tmpdir),
    }

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    wheel = dist_dir / "transect_firth-0.0.0-py3-none-any.whl"
    wheel.write_bytes(b"fake-wheel")
    oci_dest = tmp_path / "out" / 'image,type=registry,push=true,"quoted".tar'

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
    assert oci_dest.is_file()
    assert oci_dest.read_bytes() == b"fake-oci-tarball"

    recorded_args: list[str] = json.loads(record_file.read_text(encoding="utf-8"))
    assert "--push" not in recorded_args
    assert "--load" not in recorded_args
    assert "--no-cache" in recorded_args
    assert "--tag" in recorded_args
    assert recorded_args[recorded_args.index("--tag") + 1] == (
        "ghcr.io/biscuitbin/transect-firth:0.0.0"
    )
    assert recorded_args[recorded_args.index("--platform") + 1] == "linux/amd64,linux/arm64"

    output_specs = [
        recorded_args[idx + 1]
        for idx, token in enumerate(recorded_args)
        if token in {"--output", "-o"}
    ]
    assert len(output_specs) == 1
    csv_fields = next(csv.reader([output_specs[0]]))
    assert len(csv_fields) == EXPECTED_OCI_CSV_FIELDS, (
        f"unexpected exporter fields: {csv_fields!r}"
    )
    assert csv_fields[0] == "type=oci"
    assert csv_fields[1].startswith("dest=")
    assert csv_fields[1].endswith("oci-layout.tar")
    assert not any(field.startswith("push=") for field in csv_fields)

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


@pytest.mark.anyio
async def test_smoke_runtime_probe_still_fails_under_pythonoptimize_with_forbidden_artifact(
    tmp_path: Path,
) -> None:
    """In-image hygiene probe uses explicit checks so `PYTHONOPTIMIZE=2` / `-O` cannot strip it."""
    scenario_file, calls_file, env = _make_fake_smoke_docker(tmp_path)
    _, base_inspect = _base_smoke_inspect()
    scenario_file.write_text(
        json.dumps({"inspect": base_inspect, "version_stdout": "transect-firth 0.0.0\n"}),
        encoding="utf-8",
    )

    ok = await _run_container_script("smoke", "--image", "transect-firth:local", extra_env=env)
    assert ok.returncode == 0, ok.stdout + ok.stderr

    probe_calls = [
        json.loads(line)
        for line in calls_file.read_text(encoding="utf-8").splitlines()
        if "-c" in json.loads(line)
    ]
    assert len(probe_calls) == 1
    probe_script = str(probe_calls[0][-1])
    assert "assert " not in probe_script

    forbidden_bin = tmp_path / "forbidden-bin"
    forbidden_bin.mkdir()
    for tool_name in ("apk", "pip"):
        fake_tool = forbidden_bin / tool_name
        fake_tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_tool.chmod(0o755)

    probe_proc = await anyio.run_process(
        [sys.executable, "-O", "-c", probe_script],
        cwd=tmp_path,
        env=_clean_env(
            {
                "PATH": f"{forbidden_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "PYTHONOPTIMIZE": "2",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONNOUSERSITE": "1",
                "PYTHONSAFEPATH": "1",
                "PYTHONUNBUFFERED": "1",
            },
        ),
        check=False,
    )
    stdout = probe_proc.stdout.decode("utf-8", errors="replace")
    stderr = probe_proc.stderr.decode("utf-8", errors="replace")
    assert probe_proc.returncode != 0
    assert "__IMAGE_SMOKE_COMPLETE__" not in stdout
    assert "forbidden tools on PATH" in stderr
    assert "apk" in stderr
    assert "pip" in stderr
    assert "forbidden modules present in image" in stderr
    assert "pytest" in stderr
    assert "tach" in stderr
