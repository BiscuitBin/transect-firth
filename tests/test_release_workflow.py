# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Contract, behavioural, and negative-control tests for the release workflow and guards."""

import hashlib
import io
import json
import re
import sys
import tarfile
from pathlib import Path

import anyio
import pytest
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from git_helpers import ProcessResult, isolated_git_env, run_git

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify_release.py"
RELEASE_RUNBOOK = REPO_ROOT / "docs" / "release.md"
RENOVATE_CONFIG = REPO_ROOT / "renovate.json"

USES_PIN_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)(.*)$")
SHA_USES_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
VERSION_COMMENT_RE = re.compile(r"#\s*v\d+(?:\.\d+)*\b")
IMAGE_REF_RE = re.compile(
    r"^[a-z0-9.-]+(?:/[a-z0-9._-]+)+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$",
)
DRIVER_OPTS_IMAGE_RE = re.compile(
    r"^image=[a-z0-9.-]+(?:/[a-z0-9._-]+)+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$",
)
HEX_SHA_LEN = 40
SHA256_HEX_LEN = 64

ALLOWED_RELEASE_TRIGGERS = frozenset({"push", "workflow_dispatch"})
EXPECTED_READ_ONLY_JOBS = frozenset(
    {"verify", "check", "build-and-smoke", "guards"},
)
EXPECTED_ALL_JOBS = EXPECTED_READ_ONLY_JOBS | {"publish"}
EXPECTED_PUBLISH_PERMISSIONS: dict[str, str] = {
    "packages": "write",
    "contents": "write",
    "id-token": "write",
    "attestations": "write",
}
FORBIDDEN_SECRET_PATTERNS = (
    re.compile(r"\bsecrets\s*\.", re.IGNORECASE),
    re.compile(r"\bsecrets\s*\[", re.IGNORECASE),
    re.compile(r"\btojson\s*\(\s*secrets\b", re.IGNORECASE),
)
FORBIDDEN_NON_PUBLISH_TOKEN_PATTERNS = (
    *FORBIDDEN_SECRET_PATTERNS,
    re.compile(r"\bGITHUB_TOKEN\b"),
    re.compile(r"\bgithub\.token\b", re.IGNORECASE),
)
REQUIRED_PUBLISH_IF_CLAUSES = (
    "success()",
    "github.repository == 'BiscuitBin/transect-firth'",
    "vars.RELEASE_PUBLISH_ENABLED == 'true'",
    "needs.verify.result == 'success'",
    "needs.check.result == 'success'",
    "needs.build-and-smoke.result == 'success'",
    "needs.guards.result == 'success'",
    "github.event_name == 'push'",
    "github.ref_type == 'tag'",
    "startsWith(github.ref, 'refs/tags/v')",
    "needs.verify.outputs.publish == 'true'",
    "needs.guards.outputs.publish == 'true'",
)


def _load_yaml(text: str) -> object:
    """Parse YAML 1.2 safely using `ruamel.yaml` while rejecting duplicate mapping keys.

    Returns:
        Parsed YAML document object.
    """
    loader = YAML(typ="safe", pure=True)
    loader.allow_duplicate_keys = False
    parsed: object = loader.load(text)
    return parsed


def _as_dict(value: object) -> dict[str, object] | None:
    """Narrow a parsed YAML object to a string-keyed mapping when possible.

    Returns:
        A `dict[str, object]` if `value` is a string-keyed mapping, otherwise `None`.
    """
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return {str(key): item for key, item in value.items()}


def _as_step_list(value: object) -> list[dict[str, object]] | None:
    """Narrow a parsed YAML `steps` value to a list of string-keyed step mappings.

    Returns:
        List of step dicts if valid, otherwise `None`.
    """
    if not isinstance(value, list):
        return None
    steps: list[dict[str, object]] = []
    for item in value:
        step = _as_dict(item)
        if step is None:
            return None
        steps.append(step)
    return steps


def _normalize_needs(raw_needs: object) -> list[str]:
    """Normalize a job's `needs` value to a list of strings.

    Returns:
        List of needed job names.
    """
    if isinstance(raw_needs, str):
        return [raw_needs]
    if isinstance(raw_needs, list) and all(isinstance(item, str) for item in raw_needs):
        return [str(item) for item in raw_needs]
    return []


def _walk_yaml_strings(value: object) -> list[str]:
    """Collect every string key and scalar string value in a parsed YAML tree.

    Returns:
        Flat list of all string keys and string values.
    """
    found: list[str] = []
    if isinstance(value, str):
        found.append(value)
    elif isinstance(value, list):
        for item in value:
            found.extend(_walk_yaml_strings(item))
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                found.append(key)
            found.extend(_walk_yaml_strings(item))
    return found


def _collect_parsed_uses(value: object) -> list[str]:
    """Collect every `uses` value from parsed YAML mappings.

    Returns:
        List of string `uses` targets.
    """
    found: list[str] = []
    if isinstance(value, list):
        for item in value:
            found.extend(_collect_parsed_uses(item))
    elif isinstance(value, dict):
        uses = value.get("uses")
        if isinstance(uses, str):
            found.append(uses)
        for item in value.values():
            found.extend(_collect_parsed_uses(item))
    return found


def _parse_github_output(path: Path) -> dict[str, str]:
    """Parse `key=value` lines written to a simulated `$GITHUB_OUTPUT` file.

    Returns:
        Mapping of output key names to string values.
    """
    outputs: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, _, val = line.partition("=")
            outputs[key] = val
    return outputs


async def _run_verify(*args: str, cwd: Path = REPO_ROOT) -> ProcessResult:
    """Invoke `scripts/verify_release.py` through anyio in an isolated environment.

    Returns:
        Decoded process exit code, stdout, and stderr.
    """
    env = isolated_git_env(strip_virtual_env=True)
    proc = await anyio.run_process(
        [sys.executable, "-I", str(VERIFY_SCRIPT), *args],
        cwd=cwd,
        env=env,
        check=False,
    )
    return ProcessResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


async def _make_release_repo(
    tmp_path: Path,
    *,
    version: str = "0.1.0",
    changelog: str | None = None,
    create_tag: str | None = "v0.1.0",
    tag_off_main: bool = False,
) -> tuple[Path, str]:
    """Create a temp Git repo with `origin/main`, pyproject, changelog, and optional tag.

    Returns:
        Tuple of `(repo_path, head_commit_sha)`.
    """
    bare = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    bare.mkdir(parents=True)
    repo.mkdir(parents=True)
    await run_git(bare, "init", "--bare", "--initial-branch=main")
    await run_git(repo, "init", "--initial-branch=main")
    await run_git(repo, "remote", "add", "origin", str(bare))

    default_changelog = (
        "# Changelog\n\n"
        "## [Unreleased]\n\n"
        f"## [{version}] - 2026-12-10\n\n"
        "### Added\n\n"
        "- Initial release pipeline.\n"
    )
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "transect-firth"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (repo / "CHANGELOG.md").write_text(
        default_changelog if changelog is None else changelog,
        encoding="utf-8",
    )
    await run_git(repo, "add", "pyproject.toml", "CHANGELOG.md")
    await run_git(repo, "commit", "-m", "Initial release commit")
    await run_git(repo, "push", "origin", "main")
    await run_git(repo, "fetch", "origin")

    if tag_off_main:
        await run_git(repo, "checkout", "-b", "side-branch")
        (repo / "side.txt").write_text("off-main\n", encoding="utf-8")
        await run_git(repo, "add", "side.txt")
        await run_git(repo, "commit", "-m", "Commit off main")

    head_sha = (await run_git(repo, "rev-parse", "HEAD")).stdout.strip()
    if create_tag is not None:
        await run_git(repo, "tag", "-a", create_tag, "-m", f"Release {create_tag}")

    return repo, head_sha


def _write_oci_blob(blobs_dir: Path, payload: bytes) -> tuple[str, int]:
    """Write `payload` into `blobs/sha256/<hex>` and return `(digest, size)`.

    Returns:
        Tuple of `("sha256:<hex>", byte_length)`.
    """
    hex_digest = hashlib.sha256(payload).hexdigest()
    blobs_dir.mkdir(parents=True, exist_ok=True)
    (blobs_dir / hex_digest).write_bytes(payload)
    return f"sha256:{hex_digest}", len(payload)


def _write_platform_manifest(
    blobs_dir: Path,
    os_name: str,
    arch: str,
) -> tuple[str, dict[str, object]]:
    """Write layer, config, and manifest blobs for one platform into `blobs_dir`.

    Returns:
        Tuple of `(manifest_digest, index_descriptor)`.
    """
    layer_digest, layer_size = _write_oci_blob(blobs_dir, f"layer-for-{os_name}-{arch}\n".encode())
    config_payload = json.dumps(
        {
            "architecture": arch,
            "os": os_name,
            "rootfs": {"type": "layers", "diff_ids": [layer_digest]},
        },
        sort_keys=True,
    ).encode("utf-8")
    config_digest, config_size = _write_oci_blob(blobs_dir, config_payload)
    manifest_payload = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": config_digest,
                "size": config_size,
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_digest,
                    "size": layer_size,
                },
            ],
        },
        sort_keys=True,
    ).encode("utf-8")
    manifest_digest, manifest_size = _write_oci_blob(blobs_dir, manifest_payload)
    descriptor: dict[str, object] = {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "digest": manifest_digest,
        "size": manifest_size,
        "platform": {"architecture": arch, "os": os_name},
    }
    return manifest_digest, descriptor


def _build_oci_layout(
    oci_dir: Path,
    *,
    platforms: tuple[tuple[str, str], ...] = (("linux", "amd64"), ("linux", "arm64")),
    extra_descriptors: tuple[dict[str, object], ...] = (),
) -> tuple[str, dict[str, str]]:
    """Create a valid multi-arch OCI image layout directory matching `docker buildx` output.

    Returns:
        Tuple of `(index_digest, {platform_name: manifest_digest})`.
    """
    blobs_dir = oci_dir / "blobs" / "sha256"
    oci_dir.mkdir(parents=True, exist_ok=True)
    (oci_dir / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}\n', encoding="utf-8")

    manifest_descriptors: list[dict[str, object]] = []
    platform_digests: dict[str, str] = {}
    for os_name, arch in platforms:
        manifest_digest, descriptor = _write_platform_manifest(blobs_dir, os_name, arch)
        platform_digests[f"{os_name}/{arch}"] = manifest_digest
        manifest_descriptors.append(descriptor)

    manifest_descriptors.extend(extra_descriptors)
    index_blob = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": manifest_descriptors,
        },
        sort_keys=True,
    ).encode("utf-8")
    index_digest, index_size = _write_oci_blob(blobs_dir, index_blob)

    top_index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "digest": index_digest,
                "size": index_size,
            },
        ],
    }
    (oci_dir / "index.json").write_text(json.dumps(top_index, sort_keys=True), encoding="utf-8")
    return index_digest, platform_digests


def _tar_directory(src_dir: Path, tar_path: Path) -> None:
    """Pack `src_dir` contents into a plain tar archive without leading directory prefix."""
    with tarfile.open(tar_path, "w") as archive:
        for path in sorted(src_dir.rglob("*")):
            archive.add(path, arcname=path.relative_to(src_dir).as_posix(), recursive=False)


# ------------------------------------------- release workflow YAML contract ---


def _validate_external_action_pins(text: str, parsed: dict[str, object]) -> list[str]:
    """Verify every external `uses:` is pinned to a 40-char SHA with a `# vX.Y.Z` comment.

    Returns:
        Validation error messages for any unpinned or uncommented external action.
    """
    errors: list[str] = []
    raw_targets: list[str] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        if raw_line.lstrip().startswith("#"):
            continue
        match = USES_PIN_RE.match(raw_line)
        if match is None:
            continue
        target, trailing = match.group(1).strip("'\""), match.group(2)
        if target.startswith("./"):
            continue
        raw_targets.append(target)
        if not SHA_USES_RE.match(target):
            errors.append(f"line {line_no}: external action {target!r} is not pinned to a 40-SHA")
        if not VERSION_COMMENT_RE.search(trailing):
            errors.append(
                f"line {line_no}: external action {target!r} is missing a '# vX.Y.Z' comment",
            )
    if not raw_targets:
        errors.append("expected at least one pinned external action")

    parsed_external = [
        target for target in _collect_parsed_uses(parsed) if not target.startswith("./")
    ]
    errors.extend(
        f"parsed external action {target!r} is not pinned to a 40-SHA"
        for target in parsed_external
        if not SHA_USES_RE.match(target)
    )
    if len(raw_targets) != len(parsed_external):
        errors.append(
            "every external 'uses:' must be a single-line pinned reference with '# vX.Y.Z'",
        )
    return errors


def _validate_release_triggers(doc: dict[str, object]) -> list[str]:
    """Validate `push.tags` (`v<major>.<minor>.<patch>`) and `workflow_dispatch.inputs.publish`.

    Returns:
        Validation error messages for missing, broad, or misconfigured triggers.
    """
    triggers = _as_dict(doc.get("on"))
    if triggers is None:
        return ["release workflow must define an 'on' trigger mapping"]

    errors: list[str] = []
    extra = sorted(set(triggers) - ALLOWED_RELEASE_TRIGGERS)
    if extra:
        errors.append(f"release workflow declares unexpected trigger(s): {extra}")

    push_cfg = _as_dict(triggers.get("push"))
    if push_cfg != {"tags": ["v[0-9]+.[0-9]+.[0-9]+"]}:
        errors.append(
            "release workflow 'push' trigger must be scoped solely to "
            "tags: ['v[0-9]+.[0-9]+.[0-9]+']",
        )

    dispatch = _as_dict(triggers.get("workflow_dispatch"))
    inputs = _as_dict(dispatch.get("inputs")) if dispatch is not None else None
    publish_input = _as_dict(inputs.get("publish")) if inputs is not None else None
    if publish_input is None:
        errors.append("workflow_dispatch must define a 'publish' input")
    else:
        if publish_input.get("type") != "boolean":
            errors.append("workflow_dispatch.inputs.publish must have type: boolean")
        if publish_input.get("default") is not False:
            errors.append("workflow_dispatch.inputs.publish must default to false")
    return errors


def _validate_no_run_expressions_and_bash(
    job_id: str,
    steps: list[dict[str, object]],
) -> list[str]:
    """Ensure every `run:` step uses `shell: bash`, no `${{ ... }}`, and no `continue-on-error`.

    Returns:
        Validation error messages for step-level shell, injection, or error-masking issues.
    """
    errors: list[str] = []
    for idx, step in enumerate(steps, start=1):
        if "continue-on-error" in step:
            errors.append(f"job {job_id!r} step {idx} must not declare 'continue-on-error'")
        run_cmd = step.get("run")
        if isinstance(run_cmd, str):
            if "${{" in run_cmd:
                errors.append(
                    f"job {job_id!r} step {idx}: run script must not interpolate expressions",
                )
            if step.get("shell") != "bash":
                errors.append(f"job {job_id!r} step {idx} must declare 'shell: bash'")
    return errors


def _validate_docker_setup_step(
    job_id: str,
    uses: str,
    with_cfg: dict[str, object],
) -> list[str]:
    """Validate pinned images and disabled Actions caches on QEMU and Buildx setup steps.

    Returns:
        Validation error messages for unpinned images or enabled Actions caches.
    """
    errors: list[str] = []
    if uses.startswith("docker/setup-qemu-action@"):
        img = with_cfg.get("image")
        if not isinstance(img, str) or not IMAGE_REF_RE.match(img):
            errors.append(f"job {job_id!r} setup-qemu-action must pin image by sha256 digest")
        if with_cfg.get("cache-image") is not False:
            errors.append(f"job {job_id!r} setup-qemu-action must set cache-image: false")
    elif uses.startswith("docker/setup-buildx-action@"):
        driver_opts = with_cfg.get("driver-opts")
        if not isinstance(driver_opts, str) or not DRIVER_OPTS_IMAGE_RE.match(driver_opts):
            errors.append(
                f"job {job_id!r} setup-buildx-action must pin buildkit driver-opts image digest",
            )
        if with_cfg.get("cache-binary") is not False:
            errors.append(f"job {job_id!r} setup-buildx-action must set cache-binary: false")
    return errors


def _validate_read_only_step_condition(job_id: str, step: dict[str, object]) -> list[str]:
    """Validate that only upload-artifact steps carry `if:` (strictly gating on publish).

    Returns:
        Validation error messages for missing upload gates or forbidden step conditions.
    """
    uses = step.get("uses")
    if isinstance(uses, str) and uses.startswith("actions/upload-artifact@"):
        step_if = str(step.get("if") or "")
        expected_if = (
            "steps.verify.outputs.publish == 'true'"
            if job_id == "verify"
            else "needs.verify.outputs.publish == 'true'"
        )
        if step_if != expected_if:
            return [
                (
                    f"job {job_id!r} upload-artifact step must gate strictly on {expected_if!r}, "
                    f"got {step_if!r}"
                ),
            ]
        return []
    if "if" in step:
        return [f"read-only job {job_id!r} step {step.get('name')!r} must not declare 'if:'"]
    return []


def _validate_read_only_step(job_id: str, step: dict[str, object]) -> list[str]:
    """Validate checkout, setup cache, artifact upload gating, step conditions, and Docker pins.

    Returns:
        Validation error messages for unsafe action inputs or step conditions on `step`.
    """
    errors = _validate_read_only_step_condition(job_id, step)
    uses = step.get("uses")
    if not isinstance(uses, str):
        return errors
    with_cfg = _as_dict(step.get("with")) or {}
    if uses.startswith("actions/checkout@"):
        if with_cfg.get("persist-credentials") is not False:
            errors.append(f"job {job_id!r} checkout must set persist-credentials: false")
        if "ref" in with_cfg:
            errors.append(
                f"job {job_id!r} checkout must omit dynamic 'ref:' (use default github.sha)",
            )
    elif uses == "./.github/actions/setup":
        if with_cfg.get("cache") != "false":
            errors.append(f"job {job_id!r} setup step must pass cache: 'false'")
    elif uses.startswith("actions/attest"):
        errors.append(f"non-publish job {job_id!r} must not run attestation action {uses!r}")
    else:
        errors.extend(_validate_docker_setup_step(job_id, uses, with_cfg))
    return errors


def _validate_read_only_job(job_id: str, raw_job: object) -> list[str]:
    """Validate one non-publish job is read-only, unconditional, uncached, and secret-free.

    Returns:
        Validation error messages for permission, condition, checkout, or secret regressions.
    """
    job = _as_dict(raw_job)
    if job is None:
        return [f"job {job_id!r} must be a mapping"]

    checks = (
        (
            job.get("permissions") == {"contents": "read"},
            f"job {job_id!r} must declare read-only permissions: contents: read",
        ),
        ("if" not in job, f"read-only job {job_id!r} must not declare job-level 'if:'"),
        ("environment" not in job, f"non-publish job {job_id!r} must not declare 'environment'"),
        ("concurrency" not in job, f"job {job_id!r} must not override top-level concurrency"),
        ("continue-on-error" not in job, f"job {job_id!r} must not declare 'continue-on-error'"),
    )
    errors = [msg for ok, msg in checks if not ok]

    for text in _walk_yaml_strings(job):
        errors.extend(
            f"non-publish job {job_id!r} must not reference secrets or tokens ({pat.pattern})"
            for pat in FORBIDDEN_NON_PUBLISH_TOKEN_PATTERNS
            if pat.search(text)
        )

    steps = _as_step_list(job.get("steps"))
    if steps is None:
        return [*errors, f"job {job_id!r} must define a steps sequence"]

    errors.extend(_validate_no_run_expressions_and_bash(job_id, steps))
    for step in steps:
        errors.extend(_validate_read_only_step(job_id, step))
    if job_id == "verify":
        has_publish_enabled = any(
            (_as_dict(step.get("env")) or {}).get("RELEASE_PUBLISH_ENABLED")
            == "${{ vars.RELEASE_PUBLISH_ENABLED }}"
            and "--publish-enabled=" in str(step.get("run", ""))
            for step in steps
        )
        if not has_publish_enabled:
            errors.append(
                "verify job must pass vars.RELEASE_PUBLISH_ENABLED via --publish-enabled=",
            )
    else:
        has_head_check = any(
            (_as_dict(step.get("env")) or {}).get("VERIFIED_COMMIT")
            == "${{ needs.verify.outputs.commit }}"
            and "git rev-parse HEAD" in str(step.get("run", ""))
            for step in steps
        )
        if not has_head_check:
            errors.append(
                f"job {job_id!r} must confirm checked-out HEAD equals needs.verify.outputs.commit",
            )
    return errors


def _validate_publish_step_ordering(steps: list[dict[str, object]]) -> list[str]:
    """Validate pre-push tag re-check, GHCR logout after image attestation, and pre-release check.

    Returns:
        Validation error messages for missing ordering or TOCTOU/logout invariants.
    """
    errors: list[str] = []
    push_idx: int | None = None
    attest_img_idx: int | None = None
    logout_idx: int | None = None
    attest_dist_idx: int | None = None
    release_idx: int | None = None

    for idx, step in enumerate(steps):
        run_txt = str(step.get("run", ""))
        uses = str(step.get("uses", ""))
        with_cfg = _as_dict(step.get("with")) or {}
        if "push /oci" in run_txt:
            push_idx = idx
        if (
            uses.startswith("actions/attest-build-provenance@")
            and with_cfg.get(
                "push-to-registry",
            )
            is True
        ):
            attest_img_idx = idx
        if "docker logout ghcr.io" in run_txt:
            logout_idx = idx
        if (
            uses.startswith("actions/attest-build-provenance@")
            and with_cfg.get(
                "subject-path",
            )
            == "dist/*"
        ):
            attest_dist_idx = idx
        if "gh release create" in run_txt:
            release_idx = idx

    if (
        push_idx is None
        or push_idx == 0
        or "git/ref/tags/"
        not in str(
            steps[push_idx - 1].get("run", ""),
        )
    ):
        errors.append(
            "publish job must re-verify tag commit immediately before pushing image to GHCR",
        )
    if (
        logout_idx is None
        or attest_img_idx is None
        or attest_dist_idx is None
        or not (attest_img_idx < logout_idx < attest_dist_idx)
    ):
        errors.append(
            "publish job must log out of GHCR immediately after image attestation",
        )
    if release_idx is None or "git/ref/tags/" not in str(steps[release_idx].get("run", "")):
        errors.append(
            "publish job must re-verify tag commit immediately before gh release create",
        )
    return errors


def _validate_publish_steps(steps: list[dict[str, object]]) -> list[str]:
    """Validate `publish` checks out nothing, re-checks tag/digests, guards, and attests.

    Returns:
        Validation error messages for missing or unsafe publish steps.
    """
    errors = _validate_no_run_expressions_and_bash("publish", steps)
    all_runs = "\n".join(str(step.get("run", "")) for step in steps)
    attest_image_ok = False
    attest_dist_ok = False
    expected_digest_expr = "${{ needs.build-and-smoke.outputs.image_digest }}"

    for step in steps:
        if "if" in step:
            errors.append(f"publish step {step.get('name')!r} must not declare 'if:'")
        uses = step.get("uses")
        if isinstance(uses, str):
            if uses.startswith("actions/checkout@"):
                errors.append("publish job must not check out repository code")
            if uses == "./.github/actions/setup":
                errors.append("publish job must not run ./.github/actions/setup")
            if uses.startswith("actions/attest-build-provenance@"):
                with_cfg = _as_dict(step.get("with")) or {}
                if (
                    with_cfg.get("subject-name") == "${{ env.IMAGE }}"
                    and with_cfg.get("subject-digest") == expected_digest_expr
                    and with_cfg.get("push-to-registry") is True
                    and with_cfg.get("create-storage-record") is False
                ):
                    attest_image_ok = True
                elif with_cfg.get("subject-path") == "dist/*":
                    attest_dist_ok = True

    checks = (
        (
            "sha256sum" in all_runs,
            "publish job must re-verify downloaded artefact SHA-256 digests",
        ),
        (
            "ghcr.io/v2/" in all_runs
            and "::add-mask::" in all_runs
            and "sha-${SHORT_SHA}" in all_runs
            and ":pull&service=ghcr.io" in all_runs,
            "publish job must probe GHCR for both version and sha-<short> with masked pull token",
        ),
        (
            "releases/tags/" in all_runs and "repos/${GITHUB_REPOSITORY}/releases" in all_runs,
            "publish job must probe published and draft GitHub Releases before publishing",
        ),
        (
            "push /oci" in all_runs,
            "publish job must push the verified OCI layout via crane",
        ),
        (
            ":latest" not in all_runs,
            "publish job must never push a mutable :latest container image tag",
        ),
        (
            attest_image_ok,
            (
                "publish job must attest container image with push-to-registry: true and "
                "create-storage-record: false"
            ),
        ),
        (
            attest_dist_ok,
            "publish job must attest both Python distributions via subject-path: 'dist/*'",
        ),
        (
            "gh release create" in all_runs and "--verify-tag" in all_runs,
            "publish job must create GitHub release with --verify-tag attaching distributions",
        ),
    )
    errors.extend(msg for ok, msg in checks if not ok)
    errors.extend(_validate_publish_step_ordering(steps))
    return errors


def _validate_publish_job(raw_publish: object) -> list[str]:
    """Validate the `publish` job's environment, permissions, condition, dependencies, and steps.

    Returns:
        Validation error messages for publish job security or gating regressions.
    """
    job = _as_dict(raw_publish)
    if job is None:
        return ["release workflow must define job 'publish'"]

    env_cfg = job.get("environment")
    env_name = env_cfg if isinstance(env_cfg, str) else (_as_dict(env_cfg) or {}).get("name")
    needs = set(_normalize_needs(job.get("needs")))
    job_if = str(job.get("if") or "")
    errors: list[str] = []
    checks = (
        (
            job.get("permissions") == EXPECTED_PUBLISH_PERMISSIONS,
            (
                f"publish job permissions must equal {EXPECTED_PUBLISH_PERMISSIONS!r}, "
                f"got {job.get('permissions')!r}"
            ),
        ),
        (
            env_name == "release",
            f"publish job must target protected environment 'release', got {env_name!r}",
        ),
        (
            needs == EXPECTED_READ_ONLY_JOBS,
            (
                f"publish job must depend on all read-only jobs "
                f"{sorted(EXPECTED_READ_ONLY_JOBS)!r}, got {sorted(needs)!r}"
            ),
        ),
        ("concurrency" not in job, "publish job must not override top-level concurrency"),
        ("continue-on-error" not in job, "publish job must not declare 'continue-on-error'"),
    )
    errors.extend(msg for ok, msg in checks if not ok)
    errors.extend(
        f"publish job 'if:' is missing required guard clause: {clause}"
        for clause in REQUIRED_PUBLISH_IF_CLAUSES
        if clause not in job_if
    )
    if "always()" in job_if:
        errors.append("publish job 'if:' must use success(), never always()")

    steps = _as_step_list(job.get("steps"))
    if steps is None:
        return [*errors, "publish job must define a steps sequence"]
    errors.extend(_validate_publish_steps(steps))
    return errors


def _validate_build_and_smoke_steps(raw_job: object) -> list[str]:
    """Validate `build-and-smoke` unconditionally builds and smokes dists and both image arches.

    Returns:
        Validation error messages for missing Buildx env flags, wheel smoke, or dual-arch smoke.
    """
    build_job = _as_dict(raw_job)
    steps = _as_step_list(build_job.get("steps")) if build_job is not None else None
    if steps is None:
        return ["release 'build-and-smoke' job must define a steps sequence"]

    has_wheel_smoke = any(
        "if" not in step and "just wheel-smoke --dist-dir" in str(step.get("run", ""))
        for step in steps
    )
    has_image_build = any(
        "if" not in step
        and "just image" in str(step.get("run", ""))
        and "--oci-layout" in str(step.get("run", ""))
        and "linux/amd64,linux/arm64" in str(step.get("run", ""))
        and (_as_dict(step.get("env")) or {}).get("BUILDX_NO_DEFAULT_ATTESTATIONS") == "1"
        for step in steps
    )
    has_image_smoke = any(
        "if" not in step
        and "export-docker-load" in str(step.get("run", ""))
        and "docker load -i" in str(step.get("run", ""))
        and "just image-smoke" in str(step.get("run", ""))
        and "linux/amd64" in str(step.get("run", ""))
        and "linux/arm64" in str(step.get("run", ""))
        for step in steps
    )
    checks = (
        (
            has_wheel_smoke,
            "release 'build-and-smoke' job must unconditionally run 'just wheel-smoke --dist-dir'",
        ),
        (
            has_image_build,
            (
                "release 'build-and-smoke' job must unconditionally invoke "
                "'just image --platform linux/amd64,linux/arm64 --oci-layout' with "
                "BUILDX_NO_DEFAULT_ATTESTATIONS: '1'"
            ),
        ),
        (
            has_image_smoke,
            (
                "release 'build-and-smoke' job must unconditionally export and smoke both "
                "linux/amd64 and linux/arm64 from the verified OCI tar via 'just image-smoke'"
            ),
        ),
    )
    return [msg for ok, msg in checks if not ok]


def _validate_release_workflow_text(text: str) -> list[str]:
    """Parse and validate `.github/workflows/release.yml` against all ticket 14 invariants.

    Returns:
        List of validation error messages (empty when valid).
    """
    try:
        parsed = _load_yaml(text)
    except YAMLError as exc:
        return [f"invalid release workflow YAML: {exc}"]

    doc = _as_dict(parsed)
    if doc is None:
        return ["release workflow root must be a YAML mapping"]

    jobs = _as_dict(doc.get("jobs"))
    if jobs is None:
        return ["release workflow must define a 'jobs' mapping"]

    errors: list[str] = [
        *_validate_external_action_pins(text, doc),
        *_validate_release_triggers(doc),
    ]

    for item in _walk_yaml_strings(doc):
        errors.extend(
            f"release workflow must not reference repository secrets ({pat.pattern})"
            for pat in FORBIDDEN_SECRET_PATTERNS
            if pat.search(item)
        )

    concurrency = _as_dict(doc.get("concurrency"))
    env_map = _as_dict(doc.get("env")) or {}
    crane_ref = env_map.get("CRANE_IMAGE")
    top_checks = (
        (doc.get("name") != "CI", "release workflow must not share the 'CI' workflow name"),
        (
            doc.get("permissions") == {},
            "release workflow must set top-level deny-all 'permissions: {}'",
        ),
        (concurrency is not None, "release workflow must declare top-level concurrency"),
        (
            concurrency is None or concurrency.get("cancel-in-progress") is False,
            "release workflow concurrency must set cancel-in-progress: false",
        ),
        (
            isinstance(crane_ref, str) and bool(IMAGE_REF_RE.match(crane_ref)),
            "release workflow env.CRANE_IMAGE must be pinned by sha256 digest",
        ),
        (
            env_map.get("IMAGE") == "ghcr.io/biscuitbin/transect-firth",
            "release workflow env.IMAGE must be 'ghcr.io/biscuitbin/transect-firth'",
        ),
        (
            set(jobs) == EXPECTED_ALL_JOBS,
            f"release workflow jobs must be {sorted(EXPECTED_ALL_JOBS)!r}, got {sorted(jobs)!r}",
        ),
    )
    errors.extend(msg for ok, msg in top_checks if not ok)

    for job_id in sorted(EXPECTED_READ_ONLY_JOBS):
        if job_id in jobs:
            errors.extend(_validate_read_only_job(job_id, jobs[job_id]))

    check_job = _as_dict(jobs.get("check"))
    check_steps = _as_step_list(check_job.get("steps")) if check_job is not None else None
    if check_steps is None or not any(
        "if" not in step
        and isinstance(step.get("run"), str)
        and str(step.get("run")).strip() == "just check"
        for step in check_steps
    ):
        errors.append("release 'check' job must unconditionally run 'just check'")

    errors.extend(_validate_build_and_smoke_steps(jobs.get("build-and-smoke")))
    errors.extend(_validate_publish_job(jobs.get("publish")))
    return errors


def _unpin_external_action(text: str, action_repo: str) -> str:
    """Replace the current SHA pin for `action_repo` with an unpinned major version tag.

    Returns:
        Mutated YAML text with `action_repo` unpinned.
    """
    pattern = re.compile(
        rf"(^\s*-?\s*uses:\s*{re.escape(action_repo)})@[0-9a-f]{{40}}\s+#\s*(v\d+)[^\n]*",
        re.MULTILINE,
    )
    mutated, count = pattern.subn(r"\1@\2", text)
    assert count > 0, f"expected SHA-pinned reference to {action_repo!r}"
    return mutated


def _bump_external_action_pins(text: str) -> str:
    """Simulate Renovate bumping every SHA-pinned external `uses:` line to a new SHA and tag.

    Returns:
        Mutated YAML text with bumped SHA pins and version comments.
    """
    bumped_sha = "f" * HEX_SHA_LEN
    pattern = re.compile(
        r"(^\s*-?\s*uses:\s*[^@\s#]+)@[0-9a-f]{40}(\s+#\s*v)\d+(?:\.\d+)*([^\n]*)",
        re.MULTILINE,
    )
    bumped, count = pattern.subn(rf"\g<1>@{bumped_sha}\g<2>99.0.0\g<3>", text)
    assert count > 0, "expected at least one SHA-pinned external action"
    return bumped


def _release_workflow_mutations(healthy: str) -> tuple[tuple[str, str], ...]:
    """Build negative-control mutations derived from a healthy release workflow.

    Returns:
        Tuple of `(label, mutated_yaml)` pairs for deliberately broken release workflows.
    """
    return (
        ("publish-default-true", healthy.replace("default: false", "default: true", 1)),
        (
            "push-branch-trigger",
            healthy.replace(
                "      - 'v[0-9]+.[0-9]+.[0-9]+'\n",
                "      - 'v[0-9]+.[0-9]+.[0-9]+'\n    branches: ['main']\n",
            ),
        ),
        ("top-level-write", healthy.replace("permissions: {}", "permissions:\n  contents: write")),
        (
            "cancel-in-progress-true",
            healthy.replace("cancel-in-progress: false", "cancel-in-progress: true"),
        ),
        (
            "read-only-job-write",
            healthy.replace("      contents: read\n", "      contents: write\n", 1),
        ),
        (
            "publish-extra-permission",
            healthy.replace(
                "      attestations: write\n",
                "      attestations: write\n      artifact-metadata: write\n",
            ),
        ),
        (
            "publish-drop-environment",
            healthy.replace("    environment:\n      name: release\n", ""),
        ),
        (
            "publish-allow-workflow-dispatch",
            healthy.replace("github.event_name == 'push'", "github.event_name != ''"),
        ),
        (
            "publish-drop-tag-ref-type",
            healthy.replace("github.ref_type == 'tag'", "true"),
        ),
        (
            "publish-drop-guards-output",
            healthy.replace("needs.guards.outputs.publish == 'true'", "true"),
        ),
        (
            "publish-uses-always",
            healthy.replace("      success()\n", "      always()\n", 1),
        ),
        (
            "publish-drop-repo-guard",
            healthy.replace(
                "      && github.repository == 'BiscuitBin/transect-firth'\n",
                "",
            ),
        ),
        (
            "publish-drop-release-enabled-var",
            healthy.replace(
                "      && vars.RELEASE_PUBLISH_ENABLED == 'true'\n",
                "",
            ),
        ),
        (
            "verify-drop-release-enabled-var",
            healthy.replace(
                "          RELEASE_PUBLISH_ENABLED: ${{ vars.RELEASE_PUBLISH_ENABLED }}\n",
                "",
            ),
        ),
        (
            "publish-drop-pre-push-tag-recheck",
            re.sub(
                r"      - name: Re-verify tag points to verified commit immediately before "
                r"GHCR push\n.*?(?=      - name: Push verified multi-arch image to GHCR\n)",
                "",
                healthy,
                count=1,
                flags=re.DOTALL,
            ),
        ),
        (
            "publish-drop-ghcr-logout",
            healthy.replace("          docker logout ghcr.io\n", ""),
        ),
        (
            "upload-artifact-on-dry-run",
            healthy.replace("        if: needs.verify.outputs.publish == 'true'\n", "", 1),
        ),
        (
            "read-only-job-if-false",
            healthy.replace(
                "  check:\n    name: check\n",
                "  check:\n    name: check\n    if: false\n",
            ),
        ),
        (
            "check-step-if-false",
            healthy.replace(
                "      - name: Run full check\n",
                "      - name: Run full check\n        if: false\n",
            ),
        ),
        (
            "wheel-smoke-step-if-false",
            healthy.replace(
                "      - name: Smoke-test exact built distributions\n",
                "      - name: Smoke-test exact built distributions\n        if: false\n",
            ),
        ),
        (
            "image-smoke-step-if-false",
            healthy.replace(
                "      - name: Smoke-test linux/amd64 and linux/arm64 images "
                "from verified OCI layout\n",
                (
                    "      - name: Smoke-test linux/amd64 and linux/arm64 images "
                    "from verified OCI layout\n"
                    "        if: false\n"
                ),
            ),
        ),
        (
            "image-smoke-drops-arm64",
            healthy.replace(
                "          for platform in linux/amd64 linux/arm64; do\n",
                "          for platform in linux/amd64; do\n",
            ),
        ),
        (
            "crane-image-bad-prefix",
            healthy.replace(
                "CRANE_IMAGE: gcr.io/go-containerregistry/crane:",
                "CRANE_IMAGE: image=gcr.io/go-containerregistry/crane:",
            ),
        ),
        (
            "publish-drop-bearer-mask",
            healthy.replace("          printf '::add-mask::%s\\n' \"$bearer\"\n", ""),
        ),
        (
            "publish-ghcr-push-probe-scope",
            healthy.replace(
                ":pull&service=ghcr.io",
                ":pull,push&service=ghcr.io",
            ),
        ),
        (
            "drop-buildx-no-default-attestations",
            healthy.replace("          BUILDX_NO_DEFAULT_ATTESTATIONS: '1'\n", ""),
        ),
        (
            "checkout-dynamic-ref",
            healthy.replace(
                "          persist-credentials: false\n",
                (
                    "          ref: ${{ needs.verify.outputs.commit }}\n"
                    "          persist-credentials: false\n"
                ),
                1,
            ),
        ),
        (
            "publish-drop-create-storage-record-false",
            healthy.replace("create-storage-record: false", "create-storage-record: true"),
        ),
        (
            "publish-checkout-code",
            healthy.replace(
                "      - name: Re-check tag points to verified commit\n",
                (
                    "      - name: Sneaky checkout\n"
                    "        uses: actions/checkout@"
                    "3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
                    "        with:\n          persist-credentials: false\n"
                    "      - name: Re-check tag points to verified commit\n"
                ),
            ),
        ),
        ("setup-enable-cache", healthy.replace("cache: 'false'", "cache: 'true'", 1)),
        (
            "persist-credentials-true",
            healthy.replace("persist-credentials: false", "persist-credentials: true", 1),
        ),
        (
            "run-expr-injection",
            healthy.replace("run: just check", "run: echo ${{ github.ref }} && just check"),
        ),
        (
            "uses-repository-secret",
            healthy.replace(
                "run: just check",
                "env:\n          TOK: ${{ secrets.RELEASE_TOKEN }}\n        run: just check",
            ),
        ),
        (
            "non-publish-uses-github-token",
            healthy.replace(
                "run: just check",
                "env:\n          GH_TOKEN: ${{ github.token }}\n        run: just check",
            ),
        ),
        (
            "continue-on-error-step",
            healthy.replace(
                "      - name: Run full check\n",
                "      - name: Run full check\n        continue-on-error: true\n",
            ),
        ),
        (
            "unpin-crane-image",
            re.sub(
                r"gcr\.io/go-containerregistry/crane:v[0-9.]+@sha256:[0-9a-f]{64}",
                "gcr.io/go-containerregistry/crane:latest",
                healthy,
            ),
        ),
        (
            "unpin-attest-action",
            _unpin_external_action(healthy, "actions/attest-build-provenance"),
        ),
        ("unpin-checkout", _unpin_external_action(healthy, "actions/checkout")),
        (
            "duplicate-yaml-key",
            healthy.replace(
                "timeout-minutes: 10\n",
                "timeout-minutes: 10\n    timeout-minutes: 5\n",
                1,
            ),
        ),
    )


# ------------------------------------------------ verify_release.py tests ---


@pytest.mark.anyio
async def test_verify_release_passes_on_valid_tag_push(tmp_path: Path) -> None:
    """Valid vX.Y.Z tag on main matching version and non-empty changelog passes publish mode."""
    repo, head_sha = await _make_release_repo(tmp_path, version="0.1.0", create_tag="v0.1.0")
    out_file = tmp_path / "github_output.txt"
    notes_file = tmp_path / "release-notes.md"

    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name",
        "push",
        "--ref-type",
        "tag",
        "--ref",
        "refs/tags/v0.1.0",
        "--ref-name",
        "v0.1.0",
        "--publish-enabled",
        "true",
        "--commit",
        head_sha,
        "--main-ref",
        "origin/main",
        "--write-notes",
        str(notes_file),
        "--github-output",
        str(out_file),
    )
    assert result.returncode == 0, result.stdout + result.stderr

    outputs = _parse_github_output(out_file)
    assert outputs["publish"] == "true"
    assert outputs["is_dry_run"] == "false"
    assert outputs["version"] == "0.1.0"
    assert outputs["tag"] == "v0.1.0"
    assert outputs["commit"] == head_sha
    assert outputs["short_sha"] == head_sha[:7]
    assert outputs["main_status"] == "on_main"
    assert outputs["changelog_status"] == "present"
    expected_notes_sha = hashlib.sha256(notes_file.read_bytes()).hexdigest()
    assert outputs["notes_sha256"] == expected_notes_sha
    assert "Initial release pipeline." in notes_file.read_text(encoding="utf-8")


@pytest.mark.anyio
@pytest.mark.parametrize("enabled_val", ["", "false", "0"])
async def test_verify_release_refuses_tag_push_when_publish_not_enabled(
    tmp_path: Path,
    enabled_val: str,
) -> None:
    """Even a valid tag on main fails closed unless RELEASE_PUBLISH_ENABLED is 'true'."""
    repo, head_sha = await _make_release_repo(
        tmp_path / f"gate-{enabled_val or 'empty'}",
        version="0.1.0",
        create_tag="v0.1.0",
    )
    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name",
        "push",
        "--ref-type",
        "tag",
        "--ref",
        "refs/tags/v0.1.0",
        "--ref-name",
        "v0.1.0",
        f"--publish-enabled={enabled_val}",
        "--commit",
        head_sha,
        "--main-ref",
        "origin/main",
    )
    assert result.returncode != 0
    assert "RELEASE_PUBLISH_ENABLED" in result.stderr


@pytest.mark.anyio
async def test_verify_release_dry_run_on_main_at_bootstrap_version(tmp_path: Path) -> None:
    """On-demand dry run on main at 0.0.0 without a [0.0.0] changelog section succeeds."""
    bootstrap_changelog = "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- Bootstrap skeleton.\n"
    repo, head_sha = await _make_release_repo(
        tmp_path,
        version="0.0.0",
        changelog=bootstrap_changelog,
        create_tag=None,
    )
    out_file = tmp_path / "github_output.txt"

    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name",
        "workflow_dispatch",
        "--ref-type",
        "branch",
        "--ref",
        "refs/heads/main",
        "--ref-name",
        "main",
        "--publish-input",
        "false",
        "--commit",
        head_sha,
        "--main-ref",
        "origin/main",
        "--github-output",
        str(out_file),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::" in result.stdout

    outputs = _parse_github_output(out_file)
    assert outputs["publish"] == "false"
    assert outputs["is_dry_run"] == "true"
    assert outputs["version"] == "0.0.0"
    assert not outputs["tag"]
    assert outputs["main_status"] == "on_main"
    assert outputs["changelog_status"] == "missing_dry_run"


@pytest.mark.anyio
async def test_verify_release_refuses_workflow_dispatch_publish_true(tmp_path: Path) -> None:
    """On-demand workflow_dispatch with publish=true fails closed even on a valid version tag."""
    repo, head_sha = await _make_release_repo(tmp_path, version="0.1.0", create_tag="v0.1.0")

    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name",
        "workflow_dispatch",
        "--ref-type",
        "tag",
        "--ref",
        "refs/tags/v0.1.0",
        "--ref-name",
        "v0.1.0",
        "--publish-input",
        "true",
        "--commit",
        head_sha,
        "--main-ref",
        "origin/main",
    )
    assert result.returncode != 0
    assert "dry-run only" in result.stderr


@pytest.mark.anyio
async def test_verify_release_refuses_placeholder_v0_0_0_tag_push(tmp_path: Path) -> None:
    """Publishing tag v0.0.0 is refused so the bootstrap placeholder version cannot be released."""
    repo, head_sha = await _make_release_repo(tmp_path, version="0.0.0", create_tag="v0.0.0")

    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name",
        "push",
        "--ref-type",
        "tag",
        "--ref",
        "refs/tags/v0.0.0",
        "--ref-name",
        "v0.0.0",
        "--publish-enabled=true",
        "--commit",
        head_sha,
        "--main-ref",
        "origin/main",
    )
    assert result.returncode != 0
    assert "0.0.0" in result.stderr


@pytest.mark.anyio
async def test_verify_release_fails_when_tagged_commit_is_not_on_main(tmp_path: Path) -> None:
    """Guard fails when the tagged commit is on a branch not reachable from origin/main."""
    repo, head_sha = await _make_release_repo(
        tmp_path,
        version="0.1.0",
        create_tag="v0.1.0",
        tag_off_main=True,
    )

    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name",
        "push",
        "--ref-type",
        "tag",
        "--ref",
        "refs/tags/v0.1.0",
        "--ref-name",
        "v0.1.0",
        "--publish-enabled=true",
        "--commit",
        head_sha,
        "--main-ref",
        "origin/main",
    )
    assert result.returncode != 0
    assert "not on" in result.stderr


@pytest.mark.anyio
async def test_verify_release_fails_when_tag_disagrees_with_package_version(
    tmp_path: Path,
) -> None:
    """Guard fails when the pushed tag does not match pyproject.toml [project].version."""
    repo, head_sha = await _make_release_repo(tmp_path, version="0.1.0", create_tag="v0.2.0")

    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name",
        "push",
        "--ref-type",
        "tag",
        "--ref",
        "refs/tags/v0.2.0",
        "--ref-name",
        "v0.2.0",
        "--publish-enabled=true",
        "--commit",
        head_sha,
        "--main-ref",
        "origin/main",
    )
    assert result.returncode != 0
    assert "does not match" in result.stderr


@pytest.mark.anyio
@pytest.mark.parametrize("bad_tag", ["v01.0.0", "v0.1.0-rc.1", "v0.1", "0.1.0", "v0.1.0+local"])
async def test_verify_release_fails_on_malformed_version_tag(
    tmp_path: Path,
    bad_tag: str,
) -> None:
    """Guard rejects tags that are not strict v<major>.<minor>.<patch> without leading zeros."""
    repo, head_sha = await _make_release_repo(tmp_path, version="0.1.0", create_tag=bad_tag)

    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name",
        "push",
        "--ref-type",
        "tag",
        "--ref",
        f"refs/tags/{bad_tag}",
        "--ref-name",
        bad_tag,
        "--publish-enabled=true",
        "--commit",
        head_sha,
        "--main-ref",
        "origin/main",
    )
    assert result.returncode != 0
    assert "v<major>.<minor>.<patch>" in result.stderr


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("label", "changelog"),
    [
        ("missing-section", "# Changelog\n\n## [Unreleased]\n\n- Unreleased note.\n"),
        (
            "empty-section",
            "# Changelog\n\n## [Unreleased]\n\n## [0.1.0] - 2026-12-10\n\n### Added\n\n",
        ),
        (
            "html-comment-only",
            "# Changelog\n\n## [0.1.0] - 2026-12-10\n\n<!-- TODO -->\n",
        ),
        (
            "multiline-html-comment-only",
            "# Changelog\n\n## [0.1.0] - 2026-12-10\n\n### Added\n\n<!--\nTODO: fill in\n-->\n",
        ),
        (
            "empty-fenced-code-only",
            "# Changelog\n\n## [0.1.0] - 2026-12-10\n\n```text\n   \n```\n",
        ),
        (
            "link-definition-only",
            "# Changelog\n\n## [0.1.0] - 2026-12-10\n\n[docs]: https://example.invalid/docs\n",
        ),
        (
            "duplicate-section",
            (
                "# Changelog\n\n## [0.1.0] - 2026-12-10\n\n- First.\n\n"
                "## [0.1.0] - 2026-12-10\n\n- Second.\n"
            ),
        ),
        (
            "invalid-calendar-date",
            "# Changelog\n\n## [0.1.0] - 2026-02-30\n\n- Impossible date.\n",
        ),
    ],
)
async def test_verify_release_fails_on_invalid_or_empty_changelog(
    tmp_path: Path,
    label: str,
    changelog: str,
) -> None:
    """Guard fails when CHANGELOG.md lacks a single dated section with visible content."""
    repo, head_sha = await _make_release_repo(
        tmp_path / label,
        version="0.1.0",
        changelog=changelog,
        create_tag="v0.1.0",
    )

    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name",
        "push",
        "--ref-type",
        "tag",
        "--ref",
        "refs/tags/v0.1.0",
        "--ref-name",
        "v0.1.0",
        "--publish-enabled=true",
        "--commit",
        head_sha,
        "--main-ref",
        "origin/main",
    )
    assert result.returncode != 0, f"case {label!r} unexpectedly passed"
    assert "CHANGELOG.md" in result.stderr


@pytest.mark.anyio
async def test_verify_release_branch_dry_run_fails_missing_changelog_above_0_0_0(
    tmp_path: Path,
) -> None:
    """Missing changelog warning is limited to bootstrap 0.0.0; bumped versions fail closed."""
    repo, head_sha = await _make_release_repo(
        tmp_path,
        version="0.1.0",
        changelog="# Changelog\n\n## [Unreleased]\n\n- Not dated yet.\n",
        create_tag=None,
    )
    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name=workflow_dispatch",
        "--ref-type=branch",
        "--ref=refs/heads/main",
        "--ref-name=main",
        "--publish-input=false",
        f"--commit={head_sha}",
        "--main-ref=origin/main",
    )
    assert result.returncode != 0
    assert "CHANGELOG.md" in result.stderr


@pytest.mark.anyio
async def test_verify_dist_accepts_exact_two_artefacts_and_rejects_drift(tmp_path: Path) -> None:
    """`dist` guard accepts exact wheel + sdist pair and rejects wrong count, names, or dirs."""
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    wheel = dist_dir / "transect_firth-0.1.0-py3-none-any.whl"
    sdist = dist_dir / "transect_firth-0.1.0.tar.gz"
    wheel.write_bytes(b"wheel-bytes")
    sdist.write_bytes(b"sdist-bytes")
    out_file = tmp_path / "dist_output.txt"

    ok = await _run_verify(
        "dist",
        "--dist-dir",
        str(dist_dir),
        "--expected-version",
        "0.1.0",
        "--github-output",
        str(out_file),
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    outputs = _parse_github_output(out_file)
    assert outputs["dist_count"] == "2"
    assert outputs["wheel_name"] == wheel.name
    assert outputs["sdist_name"] == sdist.name
    assert outputs["wheel_sha256"] == hashlib.sha256(b"wheel-bytes").hexdigest()
    assert outputs["sdist_sha256"] == hashlib.sha256(b"sdist-bytes").hexdigest()

    # Extra file breaks artefact count guard.
    extra = dist_dir / "stray.txt"
    extra.write_text("stray", encoding="utf-8")
    too_many = await _run_verify(
        "dist",
        "--dist-dir",
        str(dist_dir),
        "--expected-version",
        "0.1.0",
    )
    assert too_many.returncode != 0
    assert "expected 2" in too_many.stderr
    extra.unlink()

    # Missing sdist breaks artefact count guard.
    sdist.unlink()
    too_few = await _run_verify("dist", "--dist-dir", str(dist_dir), "--expected-version", "0.1.0")
    assert too_few.returncode != 0
    assert "expected 2" in too_few.stderr

    # Wrong version filename fails.
    (dist_dir / "transect_firth-0.2.0.tar.gz").write_bytes(b"wrong-version")
    wrong_ver = await _run_verify(
        "dist",
        "--dist-dir",
        str(dist_dir),
        "--expected-version",
        "0.1.0",
    )
    assert wrong_ver.returncode != 0


@pytest.mark.anyio
async def test_verify_oci_image_accepts_two_platform_archive(tmp_path: Path) -> None:
    """`oci-image` guard accepts exact amd64+arm64 OCI tar archive and outputs digests."""
    oci_dir = tmp_path / "oci"
    index_digest, platform_digests = _build_oci_layout(oci_dir)
    oci_tar = tmp_path / "oci-image.tar"
    _tar_directory(oci_dir, oci_tar)
    out_file = tmp_path / "oci_output.txt"

    ok = await _run_verify(
        "oci-image",
        "--oci-tar",
        str(oci_tar),
        "--github-output",
        str(out_file),
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    outputs = _parse_github_output(out_file)
    assert outputs["image_digest"] == index_digest
    assert outputs["amd64_digest"] == platform_digests["linux/amd64"]
    assert outputs["arm64_digest"] == platform_digests["linux/arm64"]
    assert outputs["platform_count"] == "2"
    assert outputs["oci_tar_sha256"] == hashlib.sha256(oci_tar.read_bytes()).hexdigest()


@pytest.mark.anyio
async def test_verify_oci_image_rejects_platform_drift_corruption_and_unsafe_tar(
    tmp_path: Path,
) -> None:
    """`oci-image` guard rejects missing/extra platforms, corrupted blobs, and unsafe tar paths."""
    single_dir = tmp_path / "oci-single"
    _build_oci_layout(single_dir, platforms=(("linux", "amd64"),))
    single_res = await _run_verify("oci-image", "--oci-dir", str(single_dir))
    assert single_res.returncode != 0
    assert "linux/arm64" in single_res.stderr

    extra_dir = tmp_path / "oci-extra"
    _build_oci_layout(
        extra_dir,
        extra_descriptors=(
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": "sha256:" + ("0" * SHA256_HEX_LEN),
                "size": 10,
                "platform": {"architecture": "unknown", "os": "unknown"},
            },
        ),
    )
    extra_res = await _run_verify("oci-image", "--oci-dir", str(extra_dir))
    assert extra_res.returncode != 0

    tampered_dir = tmp_path / "oci-tampered"
    _build_oci_layout(tampered_dir)
    next((tampered_dir / "blobs" / "sha256").iterdir()).write_bytes(b"corrupted")
    tampered_res = await _run_verify("oci-image", "--oci-dir", str(tampered_dir))
    assert tampered_res.returncode != 0

    evil_tar = tmp_path / "evil.tar"
    with tarfile.open(evil_tar, "w") as archive:
        info = tarfile.TarInfo(name="../escape.txt")
        payload = b"evil"
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    evil_res = await _run_verify("oci-image", "--oci-tar", str(evil_tar))
    assert evil_res.returncode != 0
    assert "unsafe" in evil_res.stderr


@pytest.mark.anyio
async def test_export_docker_load_produces_valid_single_platform_docker_tar(
    tmp_path: Path,
) -> None:
    """`export-docker-load` extracts one platform with `manifest.json` and matching blobs."""
    oci_dir = tmp_path / "oci"
    _build_oci_layout(oci_dir)
    oci_tar = tmp_path / "oci-image.tar"
    _tar_directory(oci_dir, oci_tar)
    out_tar = tmp_path / "arm64.tar"

    res = await _run_verify(
        "export-docker-load",
        "--oci-tar",
        str(oci_tar),
        "--platform",
        "linux/arm64",
        "--tag",
        "transect-firth:smoke-arm64",
        "--out-tar",
        str(out_tar),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert out_tar.is_file()

    with tarfile.open(out_tar, "r") as archive:
        names = set(archive.getnames())
        assert "manifest.json" in names
        manifest_file = archive.extractfile("manifest.json")
        assert manifest_file is not None
        entries = json.loads(manifest_file.read().decode("utf-8"))
        assert len(entries) == 1
        assert entries[0]["RepoTags"] == ["transect-firth:smoke-arm64"]
        assert entries[0]["Config"] in names
        assert entries[0]["Layers"]
        assert all(layer in names for layer in entries[0]["Layers"])
        config_file = archive.extractfile(entries[0]["Config"])
        assert config_file is not None
        config = json.loads(config_file.read().decode("utf-8"))
        assert config["os"] == "linux"
        assert config["architecture"] == "arm64"

    bad = await _run_verify(
        "export-docker-load",
        "--oci-tar",
        str(oci_tar),
        "--platform",
        "linux/386",
        "--tag",
        "transect-firth:bad",
        "--out-tar",
        str(tmp_path / "bad.tar"),
    )
    assert bad.returncode != 0


@pytest.mark.anyio
async def test_verify_summary_writes_dry_run_attestation_subjects_and_digests(
    tmp_path: Path,
) -> None:
    """`summary` lists exact image + distribution subjects and digests in dry-run step summary."""
    summary_file = tmp_path / "step_summary.md"
    out_file = tmp_path / "summary_output.txt"
    wheel_sha = "a" * SHA256_HEX_LEN
    sdist_sha = "b" * SHA256_HEX_LEN
    img_digest = f"sha256:{'c' * SHA256_HEX_LEN}"
    amd64_digest = f"sha256:{'d' * SHA256_HEX_LEN}"
    arm64_digest = f"sha256:{'e' * SHA256_HEX_LEN}"

    result = await _run_verify(
        "summary",
        "--version",
        "0.0.0",
        "--commit",
        "1" * HEX_SHA_LEN,
        "--ref",
        "refs/heads/main",
        "--publish",
        "false",
        "--main-status",
        "on_main",
        "--changelog-status",
        "missing_dry_run",
        "--dist-count",
        "2",
        "--platform-count",
        "2",
        "--wheel-name",
        "transect_firth-0.0.0-py3-none-any.whl",
        "--wheel-sha256",
        wheel_sha,
        "--sdist-name",
        "transect_firth-0.0.0.tar.gz",
        "--sdist-sha256",
        sdist_sha,
        "--image-digest",
        img_digest,
        "--amd64-digest",
        amd64_digest,
        "--arm64-digest",
        arm64_digest,
        "--step-summary",
        str(summary_file),
        "--github-output",
        str(out_file),
    )
    assert result.returncode == 0, result.stdout + result.stderr

    outputs = _parse_github_output(out_file)
    assert outputs["publish"] == "false"

    summary = summary_file.read_text(encoding="utf-8")
    assert "ghcr.io/biscuitbin/transect-firth" in summary
    assert img_digest in summary
    assert amd64_digest in summary
    assert arm64_digest in summary
    assert f"sha256:{wheel_sha}" in summary
    assert f"sha256:{sdist_sha}" in summary
    assert "transect_firth-0.0.0-py3-none-any.whl" in summary
    assert "transect_firth-0.0.0.tar.gz" in summary
    assert "attestation store" in summary.lower()

    # Wrong artefact count fails summary guard.
    bad_count = await _run_verify(
        "summary",
        "--version",
        "0.0.0",
        "--commit",
        "1" * HEX_SHA_LEN,
        "--ref",
        "refs/heads/main",
        "--publish",
        "false",
        "--main-status",
        "on_main",
        "--changelog-status",
        "missing_dry_run",
        "--dist-count",
        "1",
        "--platform-count",
        "2",
        "--wheel-name",
        "transect_firth-0.0.0-py3-none-any.whl",
        "--wheel-sha256",
        wheel_sha,
        "--sdist-name",
        "transect_firth-0.0.0.tar.gz",
        "--sdist-sha256",
        sdist_sha,
        "--image-digest",
        img_digest,
        "--amd64-digest",
        amd64_digest,
        "--arm64-digest",
        arm64_digest,
    )
    assert bad_count.returncode != 0

    # Publish mode in summary refuses off-main or missing-changelog status.
    bad_publish = await _run_verify(
        "summary",
        "--version",
        "0.1.0",
        "--commit",
        "1" * HEX_SHA_LEN,
        "--ref",
        "refs/tags/v0.1.0",
        "--publish",
        "true",
        "--main-status",
        "off_main_dry_run",
        "--changelog-status",
        "present",
        "--dist-count",
        "2",
        "--platform-count",
        "2",
        "--wheel-name",
        "transect_firth-0.1.0-py3-none-any.whl",
        "--wheel-sha256",
        wheel_sha,
        "--sdist-name",
        "transect_firth-0.1.0.tar.gz",
        "--sdist-sha256",
        sdist_sha,
        "--image-digest",
        img_digest,
        "--amd64-digest",
        amd64_digest,
        "--arm64-digest",
        arm64_digest,
    )
    assert bad_publish.returncode != 0
    assert "main guard status" in bad_publish.stderr


@pytest.mark.anyio
async def test_verify_release_rejects_tag_pointing_to_different_commit(tmp_path: Path) -> None:
    """Guard fails when refs/tags/<tag> points to a different commit than checked-out HEAD."""
    repo, _first_sha = await _make_release_repo(tmp_path, version="0.1.0", create_tag="v0.1.0")
    (repo / "extra.txt").write_text("second commit\n", encoding="utf-8")
    await run_git(repo, "add", "extra.txt")
    await run_git(repo, "commit", "-m", "Second commit after tag")
    await run_git(repo, "push", "origin", "main")
    await run_git(repo, "fetch", "origin")
    second_sha = (await run_git(repo, "rev-parse", "HEAD")).stdout.strip()

    result = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name",
        "push",
        "--ref-type",
        "tag",
        "--ref",
        "refs/tags/v0.1.0",
        "--ref-name",
        "v0.1.0",
        "--publish-enabled=true",
        "--commit",
        second_sha,
        "--main-ref",
        "origin/main",
    )
    assert result.returncode != 0
    assert "points to" in result.stderr


@pytest.mark.anyio
async def test_verify_release_branch_dry_run_warns_off_main_while_tag_dry_run_fails(
    tmp_path: Path,
) -> None:
    """Branch dry run warns when off main, while a tag dry run still fails strict tag guards."""
    branch_repo, branch_sha = await _make_release_repo(
        tmp_path / "branch-dry",
        version="0.1.0",
        create_tag=None,
        tag_off_main=True,
    )
    out_file = tmp_path / "branch_out.txt"
    branch_res = await _run_verify(
        "verify",
        "--repo-root",
        str(branch_repo),
        "--event-name",
        "workflow_dispatch",
        "--ref-type",
        "branch",
        "--ref",
        "refs/heads/side-branch",
        "--ref-name",
        "side-branch",
        "--publish-input",
        "false",
        "--commit",
        branch_sha,
        "--main-ref",
        "origin/main",
        "--github-output",
        str(out_file),
    )
    assert branch_res.returncode == 0, branch_res.stdout + branch_res.stderr
    assert "::warning::" in branch_res.stdout
    assert _parse_github_output(out_file)["main_status"] == "off_main_dry_run"

    tag_repo, tag_sha = await _make_release_repo(
        tmp_path / "tag-dry",
        version="0.1.0",
        create_tag="v0.1.0",
        tag_off_main=True,
    )
    tag_res = await _run_verify(
        "verify",
        "--repo-root",
        str(tag_repo),
        "--event-name",
        "workflow_dispatch",
        "--ref-type",
        "tag",
        "--ref",
        "refs/tags/v0.1.0",
        "--ref-name",
        "v0.1.0",
        "--publish-input",
        "false",
        "--commit",
        tag_sha,
        "--main-ref",
        "origin/main",
    )
    assert tag_res.returncode != 0
    assert "not on" in tag_res.stderr


# -------------------------------------------- workflow & docs contract tests ---


def test_release_workflow_meets_contract() -> None:
    """`.github/workflows/release.yml` meets trigger, permission, guard, and pinning contracts."""
    assert RELEASE_WORKFLOW.is_file(), f"missing {RELEASE_WORKFLOW}"
    errors = _validate_release_workflow_text(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    assert errors == [], "\n".join(errors)


def test_release_workflow_validator_catches_regressions() -> None:
    """Negative controls prove validation rejects every trigger, permission, and publish drift."""
    healthy = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    for label, mutated in _release_workflow_mutations(healthy):
        assert mutated != healthy, f"mutation {label!r} did not alter release workflow"
        assert _validate_release_workflow_text(mutated), f"mutation {label!r} escaped validation"


def test_release_workflow_allows_simulated_renovate_pin_bump() -> None:
    """Valid Renovate SHA/tag bumps still pass while unpinned refs and mutations fail."""
    healthy = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    bumped = _bump_external_action_pins(healthy)
    assert bumped != healthy
    assert _validate_release_workflow_text(bumped) == []

    unpinned = _unpin_external_action(bumped, "actions/attest-build-provenance")
    assert unpinned != bumped
    assert _validate_release_workflow_text(unpinned)


def test_release_runbook_and_decision_record_exist() -> None:
    """Release runbook and release-targets decision record exist and document required topics."""
    assert RELEASE_RUNBOOK.is_file(), f"missing {RELEASE_RUNBOOK}"
    runbook_text = RELEASE_RUNBOOK.read_text(encoding="utf-8")
    for required in ("release", "GHCR", "GitHub", "dry run", "attestation"):
        assert required.lower() in runbook_text.lower(), f"runbook missing topic {required!r}"

    decision_files = sorted((REPO_ROOT / "docs" / "decisions").glob("*-release-targets.md"))
    assert len(decision_files) == 1, f"expected one release-targets decision: {decision_files}"
    decision_text = decision_files[0].read_text(encoding="utf-8")
    for required in ("## Status", "## Context", "## Decision", "## Consequences", "GHCR", "PyPI"):
        assert required in decision_text, f"decision record missing {required!r}"


def _extract_renovate_release_images(
    renovate: dict[str, object],
    release_text: str,
) -> dict[str, str]:
    """Match Renovate `release.yml` container image manager and verify round-trip replacement.

    Returns:
        Mapping of matched `depName` to rendered `autoReplaceStringTemplate` output.
    """
    matched: dict[str, str] = {}
    managers = renovate.get("customManagers")
    if not isinstance(managers, list):
        return matched
    for manager in managers:
        if not isinstance(manager, dict):
            continue
        patterns = manager.get("managerFilePatterns", [])
        if not isinstance(patterns, list) or not any("release" in str(p) for p in patterns):
            continue
        template = str(manager.get("autoReplaceStringTemplate", ""))
        for raw_pat in manager.get("matchStrings", []):
            py_pat = re.sub(r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P<\1>", str(raw_pat))
            for match in re.finditer(py_pat, release_text):
                groups = match.groupdict()
                dep_name = groups.get("depName")
                if not dep_name:
                    continue
                rendered = (
                    template.replace("{{{depName}}}", dep_name)
                    .replace("{{{newValue}}}", groups.get("currentValue", ""))
                    .replace("{{{newDigest}}}", groups.get("currentDigest", ""))
                )
                assert rendered == match.group(0), (
                    f"Renovate autoReplaceStringTemplate did not round-trip {dep_name!r}: "
                    f"{rendered!r} != {match.group(0)!r}"
                )
                matched[dep_name] = rendered
    return matched


def test_renovate_tracks_release_workflow_container_images() -> None:
    """`renovate.json` tracks and round-trips all digest-pinned images in `release.yml`."""
    renovate: dict[str, object] = json.loads(RENOVATE_CONFIG.read_text(encoding="utf-8"))
    release_text = RELEASE_WORKFLOW.read_text(encoding="utf-8")

    expected_images = {
        "gcr.io/go-containerregistry/crane",
        "docker.io/tonistiigi/binfmt",
        "docker.io/moby/buildkit",
    }
    found = _extract_renovate_release_images(renovate, release_text)
    assert set(found) == expected_images, (
        f"renovate customManager matched {sorted(found)!r}, expected {sorted(expected_images)!r}"
    )

    # Negative control: dropping the release manager fails matching.
    without_release = dict(renovate)
    managers = renovate.get("customManagers")
    assert isinstance(managers, list)
    without_release["customManagers"] = [
        mgr
        for mgr in managers
        if not (
            isinstance(mgr, dict)
            and any("release" in str(p) for p in mgr.get("managerFilePatterns", []))
        )
    ]
    assert _extract_renovate_release_images(without_release, release_text) == {}


@pytest.mark.anyio
async def test_verify_oci_image_rejects_duplicate_tar_entries(tmp_path: Path) -> None:
    """`verify_release.py oci-image` rejects OCI tar archives with duplicate member paths."""
    dup_tar = tmp_path / "dup.tar"
    with tarfile.open(dup_tar, "w") as archive:
        for payload in (b'{"imageLayoutVersion":"1.0.0"}', b'{"imageLayoutVersion":"1.0.0"}'):
            info = tarfile.TarInfo(name="oci-layout")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    dup_res = await _run_verify("oci-image", "--oci-tar", str(dup_tar))
    assert dup_res.returncode != 0
    assert "duplicate" in dup_res.stderr


@pytest.mark.anyio
async def test_verify_oci_image_rejects_config_arch_mismatch(tmp_path: Path) -> None:
    """`verify_release.py oci-image` rejects config JSON whose architecture mismatches index."""
    bad_cfg_dir = tmp_path / "bad-cfg-oci"
    _build_oci_layout(bad_cfg_dir)
    blobs = bad_cfg_dir / "blobs" / "sha256"

    def _put_blob(obj: object) -> tuple[str, int]:
        raw = json.dumps(obj).encode("utf-8")
        hex_digest = hashlib.sha256(raw).hexdigest()
        (blobs / hex_digest).write_bytes(raw)
        return f"sha256:{hex_digest}", len(raw)

    index = json.loads((bad_cfg_dir / "index.json").read_text(encoding="utf-8"))
    outer = json.loads(
        (blobs / index["manifests"][0]["digest"].removeprefix("sha256:")).read_text(
            encoding="utf-8",
        ),
    )
    amd64_entry = next(m for m in outer["manifests"] if m["platform"]["architecture"] == "amd64")
    manifest_obj = json.loads(
        (blobs / amd64_entry["digest"].removeprefix("sha256:")).read_text(encoding="utf-8"),
    )
    manifest_obj["config"]["digest"], manifest_obj["config"]["size"] = _put_blob(
        {"architecture": "arm64", "os": "linux"},
    )
    amd64_entry["digest"], amd64_entry["size"] = _put_blob(manifest_obj)
    index["manifests"][0]["digest"], index["manifests"][0]["size"] = _put_blob(outer)
    (bad_cfg_dir / "index.json").write_text(json.dumps(index), encoding="utf-8")

    cfg_res = await _run_verify("oci-image", "--oci-dir", str(bad_cfg_dir))
    assert cfg_res.returncode != 0
    assert "config JSON declares" in cfg_res.stderr


@pytest.mark.anyio
async def test_verify_changelog_preserves_fenced_code_and_non_version_links(
    tmp_path: Path,
) -> None:
    """Changelog extraction ignores headings inside fenced code blocks and keeps ref links."""
    changelog = (
        "# Changelog\n\n"
        "## [0.1.0] - 2026-12-10\n\n"
        "### Added\n\n"
        "- See [release docs] for details.\n\n"
        "```markdown\n"
        "## [0.1.0] - not a real heading\n"
        "```\n\n"
        "[release docs]: https://example.invalid/docs\n\n"
        "[0.1.0]: https://github.com/BiscuitBin/transect-firth/releases/tag/v0.1.0\n"
    )
    repo, head_sha = await _make_release_repo(
        tmp_path,
        version="0.1.0",
        changelog=changelog,
        create_tag="v0.1.0",
    )
    notes_file = tmp_path / "notes.md"
    res = await _run_verify(
        "verify",
        "--repo-root",
        str(repo),
        "--event-name=push",
        "--ref-type=tag",
        "--ref=refs/tags/v0.1.0",
        "--ref-name=v0.1.0",
        "--publish-enabled=true",
        f"--commit={head_sha}",
        "--main-ref=origin/main",
        f"--write-notes={notes_file}",
    )
    assert res.returncode == 0, res.stdout + res.stderr
    notes_text = notes_file.read_text(encoding="utf-8")
    assert "[release docs]: https://example.invalid/docs" in notes_text
    assert "## [0.1.0] - not a real heading" in notes_text
    assert "releases/tag/v0.1.0" not in notes_text


@pytest.mark.anyio
async def test_verify_summary_rejects_invalid_metadata_and_publish_ref_mismatch(
    tmp_path: Path,
) -> None:
    """`verify_release.py summary` validates version, commit SHA, publish ref, and dist names."""
    digest = "sha256:" + "a" * SHA256_HEX_LEN
    file_hex = "b" * SHA256_HEX_LEN
    valid_sha = "c" * HEX_SHA_LEN

    base = [
        "summary",
        "--version",
        "0.1.0",
        "--commit",
        valid_sha,
        "--ref",
        "refs/tags/v0.1.0",
        "--publish",
        "true",
        "--main-status",
        "on_main",
        "--changelog-status",
        "present",
        "--dist-count",
        "2",
        "--platform-count",
        "2",
        "--wheel-name",
        "transect_firth-0.1.0-py3-none-any.whl",
        "--wheel-sha256",
        file_hex,
        "--sdist-name",
        "transect_firth-0.1.0.tar.gz",
        "--sdist-sha256",
        file_hex,
        "--image-digest",
        digest,
        "--amd64-digest",
        digest,
        "--arm64-digest",
        digest,
    ]
    ok = await _run_verify(*base, "--step-summary", str(tmp_path / "ok.md"))
    assert ok.returncode == 0, ok.stdout + ok.stderr

    # Placeholder 0.0.0 refused when publish=true
    bad_zero = list(base)
    bad_zero[bad_zero.index("0.1.0")] = "0.0.0"
    res_zero = await _run_verify(*bad_zero)
    assert res_zero.returncode != 0
    assert "0.0.0" in res_zero.stderr

    # Non-tag ref refused when publish=true
    bad_ref = list(base)
    bad_ref[bad_ref.index("refs/tags/v0.1.0")] = "refs/heads/main"
    res_ref = await _run_verify(*bad_ref)
    assert res_ref.returncode != 0
    assert "--ref" in res_ref.stderr

    # Bad commit SHA refused
    bad_commit = list(base)
    bad_commit[bad_commit.index(valid_sha)] = "not-a-sha"
    res_commit = await _run_verify(*bad_commit)
    assert res_commit.returncode != 0
    assert "--commit" in res_commit.stderr

    # Mismatched wheel name refused
    bad_wheel = list(base)
    bad_wheel[bad_wheel.index("transect_firth-0.1.0-py3-none-any.whl")] = "other-0.1.0.whl"
    res_wheel = await _run_verify(*bad_wheel)
    assert res_wheel.returncode != 0
    assert "--wheel-name" in res_wheel.stderr


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("arch", "desc_variant", "cfg_variant", "expect_ok"),
    [
        ("arm64", "v8", "v8", True),
        ("arm64", "v8", None, True),
        ("arm64", "v7", None, False),
        ("amd64", "v3", None, False),
        ("amd64", None, "v3", False),
    ],
)
async def test_verify_oci_image_validates_descriptor_and_config_cpu_variants(
    tmp_path: Path,
    arch: str,
    desc_variant: str | None,
    cfg_variant: str | None,
    *,
    expect_ok: bool,
) -> None:
    """`verify_release.py oci-image` accepts baseline variants and rejects non-baseline ones."""
    oci_dir = tmp_path / f"oci-{arch}-{desc_variant}-{cfg_variant}"
    _build_oci_layout(oci_dir)
    blobs = oci_dir / "blobs" / "sha256"

    def _put_blob(obj: object) -> tuple[str, int]:
        raw = json.dumps(obj).encode("utf-8")
        hex_digest = hashlib.sha256(raw).hexdigest()
        (blobs / hex_digest).write_bytes(raw)
        return f"sha256:{hex_digest}", len(raw)

    index = json.loads((oci_dir / "index.json").read_text(encoding="utf-8"))
    outer = json.loads(
        (blobs / index["manifests"][0]["digest"].removeprefix("sha256:")).read_text("utf-8"),
    )
    entry = next(m for m in outer["manifests"] if m["platform"]["architecture"] == arch)
    if desc_variant is not None:
        entry["platform"]["variant"] = desc_variant
    if cfg_variant is not None:
        manifest = json.loads(
            (blobs / entry["digest"].removeprefix("sha256:")).read_text("utf-8"),
        )
        cfg = json.loads(
            (blobs / manifest["config"]["digest"].removeprefix("sha256:")).read_text("utf-8"),
        )
        cfg["variant"] = cfg_variant
        manifest["config"]["digest"], manifest["config"]["size"] = _put_blob(cfg)
        entry["digest"], entry["size"] = _put_blob(manifest)
    index["manifests"][0]["digest"], index["manifests"][0]["size"] = _put_blob(outer)
    (oci_dir / "index.json").write_text(json.dumps(index), encoding="utf-8")

    res = await _run_verify("oci-image", "--oci-dir", str(oci_dir))
    if expect_ok:
        assert res.returncode == 0, res.stdout + res.stderr
    else:
        assert res.returncode != 0
        assert "unsupported CPU variant" in res.stderr
