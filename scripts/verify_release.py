# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Verify release triggers, tags, main ancestry, changelog, artefacts, and dry-run summary."""

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_IMAGE_NAME = "ghcr.io/biscuitbin/transect-firth"
DEFAULT_PLATFORMS = ("linux/amd64", "linux/arm64")
EXPECTED_DIST_COUNT = 2
EXPECTED_PLATFORM_COUNT = 2
SHORT_SHA_LEN = 7
FULL_SHA_LEN = 40
SHA256_HEX_LEN = 64

_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_TAG_RE = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")
_LINK_REF_RE = re.compile(
    r"^\[(?:Unreleased|(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))\]:\s+\S+",
)
_ANY_LINK_REF_RE = re.compile(r"^\[[^\]]+\]:\s+\S+")
_HRULE_RE = re.compile(r"^(?:[-*_]\s*){3,}$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_ALLOWED_PLATFORM_VARIANTS: dict[str, frozenset[str]] = {
    "linux/amd64": frozenset({""}),
    "linux/arm64": frozenset({"", "v8"}),
}

_INDEX_MEDIA_TYPES = frozenset(
    {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    },
)
_MANIFEST_MEDIA_TYPES = frozenset(
    {
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    },
)
_GIT_REPO_ENV_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_GRAFT_FILE",
    "GIT_REPLACE_REF_BASE",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
)


class ReleaseVerifyError(Exception):
    """Raised when a release verification guard fails."""


@dataclass(frozen=True)
class ReleaseMode:
    """Resolved trigger mode for one release workflow run."""

    publish: bool
    is_dry_run: bool
    is_tag_ref: bool
    tag: str


@dataclass(frozen=True)
class OciImageInspection:
    """Verified multi-arch OCI image layout digests and platform count."""

    image_digest: str
    platform_digests: dict[str, str]
    oci_tar_sha256: str


def _git_env() -> dict[str, str]:
    """Return a copy of `os.environ` stripped of repo-redirecting `GIT_*` overrides.

    Returns:
        Sanitized environment mapping for invoking `git` against `--repo-root`.
    """
    env = os.environ.copy()
    for var in _GIT_REPO_ENV_VARS:
        env.pop(var, None)
    return env


def _run_git(git_bin: str, repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Execute a git command against `repo_root` without invoking a shell.

    Returns:
        Completed process capturing stdout and stderr as UTF-8 text.
    """
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, *args],
        cwd=repo_root,
        env=_git_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def _sha256_file(path: Path) -> str:
    """Return the lowercase hex SHA-256 digest of a regular file.

    Returns:
        64-character lowercase hex SHA-256 digest.
    """
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _write_github_outputs(output_path: Path | None, values: Mapping[str, str]) -> None:
    """Append validated single-line `key=value` entries to a GitHub Actions output file.

    Raises:
        ReleaseVerifyError: If any key or value contains line breaks.
    """
    if output_path is None:
        return
    lines: list[str] = []
    for key, value in values.items():
        if any(ch in key or ch in value for ch in ("\n", "\r")):
            msg = f"refusing to write multiline GitHub output for {key!r}"
            raise ReleaseVerifyError(msg)
        lines.append(f"{key}={value}\n")
    with output_path.open("a", encoding="utf-8") as fh:
        fh.writelines(lines)


def _validate_tag_ref(ref: str, ref_name: str) -> None:
    """Validate that a tag ref matches strict `v<major>.<minor>.<patch>` syntax.

    Raises:
        ReleaseVerifyError: If `ref` or `ref_name` does not match a strict version tag.
    """
    if ref != f"refs/tags/{ref_name}":
        msg = f"tag ref {ref!r} does not match refs/tags/{ref_name}"
        raise ReleaseVerifyError(msg)
    if not _TAG_RE.fullmatch(ref_name):
        msg = (
            f"tag {ref_name!r} does not match strict v<major>.<minor>.<patch> "
            "(no leading zeros, prereleases, or build metadata)"
        )
        raise ReleaseVerifyError(msg)


def _resolve_mode(args: argparse.Namespace) -> ReleaseMode:
    """Validate workflow trigger event, ref shape, publish gate, and `publish` input strictly.

    Returns:
        Resolved `ReleaseMode` describing publish vs dry-run execution.

    Raises:
        ReleaseVerifyError: If the event, ref, publish gate, or `publish` input is disallowed.
    """
    event_name = str(args.event_name)
    ref_type = str(args.ref_type)
    ref = str(args.ref)
    ref_name = str(args.ref_name)
    publish_input = str(args.publish_input)
    publish_enabled = str(args.publish_enabled)

    if event_name == "push":
        if ref_type != "tag":
            msg = f"push event must run on ref_type 'tag', got {ref_type!r}"
            raise ReleaseVerifyError(msg)
        _validate_tag_ref(ref, ref_name)
        if publish_enabled.strip().lower() != "true":
            msg = (
                "publishing is disabled (RELEASE_PUBLISH_ENABLED is not 'true'): "
                "configure the protected 'release' environment and v* tag protection "
                "ruleset first, then set repository variable RELEASE_PUBLISH_ENABLED=true "
                "(see docs/release.md)"
            )
            raise ReleaseVerifyError(msg)
        return ReleaseMode(publish=True, is_dry_run=False, is_tag_ref=True, tag=ref_name)

    if event_name != "workflow_dispatch":
        msg = f"unsupported release trigger event: {event_name!r}"
        raise ReleaseVerifyError(msg)

    normalized = publish_input.strip().lower()
    if normalized == "true":
        msg = (
            "workflow_dispatch publish=true is disabled: on-demand runs are dry-run only; "
            "push a v<major>.<minor>.<patch> tag on main to cut a release"
        )
        raise ReleaseVerifyError(msg)
    if normalized not in {"", "false"}:
        msg = f"unexpected workflow_dispatch publish input: {publish_input!r}"
        raise ReleaseVerifyError(msg)

    is_tag = ref_type == "tag"
    if is_tag:
        _validate_tag_ref(ref, ref_name)
    return ReleaseMode(
        publish=False,
        is_dry_run=True,
        is_tag_ref=is_tag,
        tag=ref_name if is_tag else "",
    )


def _read_package_metadata(repo_root: Path) -> tuple[str, str]:
    """Read and validate `[project].name` and `[project].version` from `pyproject.toml`.

    Returns:
        Tuple of `(package_name, version)`.

    Raises:
        ReleaseVerifyError: If `pyproject.toml` is missing, invalid, or uses a non-SemVer version.
    """
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        msg = f"pyproject.toml not found at {pyproject_path}"
        raise ReleaseVerifyError(msg)
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        msg = f"failed to parse {pyproject_path}: {exc}"
        raise ReleaseVerifyError(msg) from exc

    project = data.get("project")
    if not isinstance(project, dict):
        msg = "pyproject.toml is missing a [project] table"
        raise ReleaseVerifyError(msg)

    name = project.get("name")
    version = project.get("version")
    if not isinstance(name, str) or not name:
        msg = "pyproject.toml [project].name must be a non-empty string"
        raise ReleaseVerifyError(msg)
    if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
        msg = (
            f"pyproject.toml [project].version {version!r} must match "
            "strict <major>.<minor>.<patch>"
        )
        raise ReleaseVerifyError(msg)
    return name, version


def _rev_parse_commit(git_bin: str, repo_root: Path, ref: str, *, label: str) -> str:
    """Resolve `ref` to a 40-character commit SHA.

    Returns:
        Resolved 40-character lowercase Git commit SHA.

    Raises:
        ReleaseVerifyError: If `ref` does not resolve to a valid commit.
    """
    proc = _run_git(git_bin, repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not _COMMIT_SHA_RE.fullmatch(sha):
        msg = f"{label} ({ref!r}) does not resolve to a commit"
        raise ReleaseVerifyError(msg)
    return sha


def _verify_git_commit_and_ancestry(
    *,
    repo_root: Path,
    mode: ReleaseMode,
    version: str,
    commit_ref: str,
    main_ref: str,
) -> tuple[str, str]:
    """Verify tag/version match, commit binding, and `origin/main` ancestry.

    Returns:
        Tuple of `(resolved_commit_sha, main_status)`.

    Raises:
        ReleaseVerifyError: If a tag, version, commit, or ancestry guard fails.
    """
    git_bin = shutil.which("git")
    if git_bin is None:
        msg = "executable not found: git"
        raise ReleaseVerifyError(msg)

    checked_out_sha = _rev_parse_commit(git_bin, repo_root, commit_ref, label="commit")
    head_sha = _rev_parse_commit(git_bin, repo_root, "HEAD", label="HEAD")
    if checked_out_sha != head_sha:
        msg = f"checked-out HEAD ({head_sha}) does not match requested commit ({checked_out_sha})"
        raise ReleaseVerifyError(msg)

    if mode.publish and version == "0.0.0":
        msg = "refusing to publish placeholder bootstrap version 0.0.0"
        raise ReleaseVerifyError(msg)

    if mode.is_tag_ref:
        expected_tag = f"v{version}"
        if mode.tag != expected_tag:
            msg = (
                f"tag {mode.tag!r} does not match pyproject.toml [project].version "
                f"{version!r} (expected {expected_tag!r})"
            )
            raise ReleaseVerifyError(msg)
        tagged_sha = _rev_parse_commit(
            git_bin,
            repo_root,
            f"refs/tags/{mode.tag}",
            label=f"tag refs/tags/{mode.tag}",
        )
        if tagged_sha != checked_out_sha:
            msg = f"tag {mode.tag!r} points to {tagged_sha}, not checked-out {checked_out_sha}"
            raise ReleaseVerifyError(msg)

    main_sha = _rev_parse_commit(
        git_bin,
        repo_root,
        main_ref,
        label=f"main ref {main_ref!r} (ensure fetch-depth: 0)",
    )
    ancestry = _run_git(
        git_bin,
        repo_root,
        "merge-base",
        "--is-ancestor",
        checked_out_sha,
        main_sha,
    )
    if ancestry.returncode == 0:
        return checked_out_sha, "on_main"
    if ancestry.returncode == 1:
        detail = f"commit {checked_out_sha} is not on {main_ref!r} ({main_sha})"
        if mode.publish or mode.is_tag_ref:
            raise ReleaseVerifyError(detail)
        sys.stdout.write(f"::warning::{detail} (allowed only in branch dry run)\n")
        return checked_out_sha, "off_main_dry_run"

    err = (ancestry.stderr or ancestry.stdout).strip()
    msg = f"git merge-base failed checking {checked_out_sha} against {main_ref!r}: {err}"
    raise ReleaseVerifyError(msg)


def _validate_changelog_heading(line: str, version: str) -> None:
    """Validate that a matching `## [<version>]` heading carries a real ISO calendar date.

    Raises:
        ReleaseVerifyError: If the heading syntax or ISO calendar date is invalid.
    """
    dated_prefix = f"## [{version}] - "
    if not line.startswith(dated_prefix):
        msg = f"CHANGELOG.md heading {line!r} must use format '## [{version}] - YYYY-MM-DD'"
        raise ReleaseVerifyError(msg)
    raw_date = line.removeprefix(dated_prefix).strip()
    if not _ISO_DATE_RE.fullmatch(raw_date):
        msg = f"CHANGELOG.md heading {line!r} has invalid date {raw_date!r}"
        raise ReleaseVerifyError(msg)
    try:
        dt.date.fromisoformat(raw_date)
    except ValueError as exc:
        msg = f"CHANGELOG.md heading {line!r} has invalid calendar date {raw_date!r}"
        raise ReleaseVerifyError(msg) from exc


def _update_fence_state(line: str, *, in_fence: bool, fence_char: str) -> tuple[bool, str, bool]:
    """Track Markdown fenced code blocks while scanning changelog lines.

    Returns:
        Tuple of `(new_in_fence, new_fence_char, is_fence_line)`.
    """
    stripped = line.lstrip()
    if not in_fence and stripped.startswith(("```", "~~~")):
        return True, stripped[0], True
    if in_fence and stripped.startswith(fence_char * 3):
        return False, "", True
    return in_fence, fence_char, False


def _collect_changelog_sections(lines: Sequence[str], version: str) -> list[list[str]]:
    """Scan changelog lines outside fenced code blocks and collect sections for `version`.

    Returns:
        List of section body line lists matching `## [<version>] - YYYY-MM-DD`.
    """
    version_prefix = f"## [{version}]"
    matched_sections: list[list[str]] = []
    collecting = False
    in_fence = False
    fence_char = ""
    current_lines: list[str] = []

    for line in lines:
        in_fence, fence_char, is_fence_line = _update_fence_state(
            line,
            in_fence=in_fence,
            fence_char=fence_char,
        )
        if not is_fence_line and not in_fence:
            if collecting and (line.startswith("## ") or _LINK_REF_RE.match(line)):
                matched_sections.append(current_lines)
                current_lines = []
                collecting = False
            if line.startswith(version_prefix):
                _validate_changelog_heading(line, version)
                collecting = True
                current_lines = []
                continue
        if collecting:
            current_lines.append(line)

    if collecting:
        matched_sections.append(current_lines)
    return matched_sections


def _has_visible_changelog_content(section_lines: Sequence[str]) -> bool:
    """Check whether `section_lines` contain visible release-note content.

    Rejects comment-only sections (such as `<!-- TODO -->`), unclosed HTML comments,
    headings alone, horizontal rules alone, link reference definitions alone, and empty
    fenced code blocks.

    Returns:
        `True` if at least one visible non-heading content line exists, else `False`.
    """
    cleaned = _HTML_COMMENT_RE.sub("", "\n".join(section_lines))
    if "<!--" in cleaned:
        return False

    in_fence = False
    fence_char = ""
    fence_has_content = False
    for line in cleaned.splitlines():
        prev_in_fence = in_fence
        in_fence, fence_char, is_fence_line = _update_fence_state(
            line,
            in_fence=in_fence,
            fence_char=fence_char,
        )
        if is_fence_line:
            if prev_in_fence and not in_fence and fence_has_content:
                return True
            fence_has_content = False
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if in_fence:
            fence_has_content = True
            continue
        if (
            stripped.startswith("#")
            or _HRULE_RE.fullmatch(stripped)
            or _ANY_LINK_REF_RE.match(stripped)
        ):
            continue
        return True
    return False


def _extract_changelog_section(changelog_path: Path, version: str) -> str | None:
    """Extract the unique dated `## [<version>] - YYYY-MM-DD` section from `CHANGELOG.md`.

    Returns:
        Trimmed section text (ending with a newline) if present with visible content, else `None`.

    Raises:
        ReleaseVerifyError: If `CHANGELOG.md` is unreadable, has a duplicate section, or uses an
            invalid heading date for `version`.
    """
    if not changelog_path.is_file():
        msg = f"CHANGELOG.md not found at {changelog_path}"
        raise ReleaseVerifyError(msg)

    matched_sections = _collect_changelog_sections(
        changelog_path.read_text(encoding="utf-8").splitlines(),
        version,
    )
    if len(matched_sections) > 1:
        msg = f"CHANGELOG.md contains {len(matched_sections)} sections for version {version}"
        raise ReleaseVerifyError(msg)
    if not matched_sections:
        return None

    section_lines = matched_sections[0]
    if not _has_visible_changelog_content(section_lines):
        return None

    body = "\n".join(section_lines).strip()
    return f"{body}\n"


def _cmd_verify(args: argparse.Namespace) -> int:
    """Run trigger, tag, version, `origin/main` ancestry, and changelog guards.

    Returns:
        Zero on success.

    Raises:
        ReleaseVerifyError: If any release guard fails.
    """
    repo_root = Path(args.repo_root).resolve()
    mode = _resolve_mode(args)
    _pkg_name, version = _read_package_metadata(repo_root)
    commit_sha, main_status = _verify_git_commit_and_ancestry(
        repo_root=repo_root,
        mode=mode,
        version=version,
        commit_ref=args.commit,
        main_ref=args.main_ref,
    )

    notes = _extract_changelog_section(repo_root / "CHANGELOG.md", version)
    notes_sha256 = ""
    if notes is None:
        detail = (
            f"CHANGELOG.md must contain exactly one dated section headed "
            f"'## [{version}] - YYYY-MM-DD' with visible release-note content"
        )
        if mode.publish or mode.is_tag_ref or version != "0.0.0":
            raise ReleaseVerifyError(detail)
        sys.stdout.write(
            f"::warning::{detail} (allowed only for bootstrap 0.0.0 branch dry run)\n"
        )
        changelog_status = "missing_dry_run"
    else:
        changelog_status = "present"
        if args.write_notes is not None:
            notes_path = Path(args.write_notes)
            notes_path.parent.mkdir(parents=True, exist_ok=True)
            notes_path.write_text(notes, encoding="utf-8")
            notes_sha256 = _sha256_file(notes_path)

    _write_github_outputs(
        Path(args.github_output) if args.github_output is not None else None,
        {
            "publish": "true" if mode.publish else "false",
            "is_dry_run": "true" if mode.is_dry_run else "false",
            "version": version,
            "tag": mode.tag,
            "commit": commit_sha,
            "short_sha": commit_sha[:SHORT_SHA_LEN],
            "main_status": main_status,
            "changelog_status": changelog_status,
            "notes_sha256": notes_sha256,
        },
    )
    mode_label = "publish" if mode.publish else "dry-run"
    sys.stdout.write(
        f"verify_release: mode={mode_label} version={version} commit={commit_sha} "
        f"main={main_status} changelog={changelog_status}\n",
    )
    return 0


def _cmd_dist(args: argparse.Namespace) -> int:
    """Verify `dist/` holds only the exact wheel and source distribution for `version`.

    Returns:
        Zero on success.

    Raises:
        ReleaseVerifyError: If file count, file types, or filenames do not match expectations.
    """
    dist_dir = Path(args.dist_dir).resolve()
    if not dist_dir.is_dir():
        msg = f"dist directory does not exist: {dist_dir}"
        raise ReleaseVerifyError(msg)

    version = args.expected_version
    if version is None:
        _pkg_name, version = _read_package_metadata(Path(args.repo_root).resolve())
    elif not _SEMVER_RE.fullmatch(version):
        msg = f"expected version {version!r} must match <major>.<minor>.<patch>"
        raise ReleaseVerifyError(msg)

    entries = sorted(dist_dir.iterdir(), key=lambda p: p.name)
    non_regular = [entry.name for entry in entries if entry.is_symlink() or not entry.is_file()]
    if non_regular:
        msg = f"dist directory contains non-regular entries: {non_regular}"
        raise ReleaseVerifyError(msg)

    if len(entries) != EXPECTED_DIST_COUNT:
        names = [entry.name for entry in entries]
        msg = (
            f"dist artefact count mismatch: expected {EXPECTED_DIST_COUNT} files, "
            f"found {len(entries)}: {names}"
        )
        raise ReleaseVerifyError(msg)

    wheel_name = f"transect_firth-{version}-py3-none-any.whl"
    sdist_name = f"transect_firth-{version}.tar.gz"
    expected_names = sorted([wheel_name, sdist_name])
    actual_names = [entry.name for entry in entries]
    if actual_names != expected_names:
        msg = f"dist files {actual_names} do not match expected {expected_names}"
        raise ReleaseVerifyError(msg)

    wheel_sha = _sha256_file(dist_dir / wheel_name)
    sdist_sha = _sha256_file(dist_dir / sdist_name)
    _write_github_outputs(
        Path(args.github_output) if args.github_output is not None else None,
        {
            "wheel_name": wheel_name,
            "wheel_sha256": wheel_sha,
            "sdist_name": sdist_name,
            "sdist_sha256": sdist_sha,
            "dist_count": str(EXPECTED_DIST_COUNT),
        },
    )
    sys.stdout.write(
        f"verify_release dist: {wheel_name} (sha256:{wheel_sha}), "
        f"{sdist_name} (sha256:{sdist_sha})\n",
    )
    return 0


def _read_json_object(path: Path, *, label: str) -> dict[str, object]:
    """Read a UTF-8 JSON file and require a top-level object mapping.

    Returns:
        Parsed dictionary with string keys.

    Raises:
        ReleaseVerifyError: If the file cannot be read or is not a JSON object.
    """
    try:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        msg = f"failed to read {label} ({path}): {exc}"
        raise ReleaseVerifyError(msg) from exc
    if not isinstance(loaded, dict):
        msg = f"{label} ({path}) must be a JSON object"
        raise ReleaseVerifyError(msg)
    return {str(k): v for k, v in loaded.items()}


def _verify_oci_blob(oci_dir: Path, descriptor: dict[str, object], *, label: str) -> Path:
    """Verify an OCI descriptor's digest format, blob existence, byte size, and SHA-256.

    Returns:
        Path to the verified blob file inside `blobs/sha256/`.

    Raises:
        ReleaseVerifyError: If the descriptor or backing blob is missing or corrupted.
    """
    digest = descriptor.get("digest")
    size = descriptor.get("size")
    if not isinstance(digest, str) or not _SHA256_DIGEST_RE.fullmatch(digest):
        msg = f"{label}: invalid sha256 digest {digest!r}"
        raise ReleaseVerifyError(msg)
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        msg = f"{label}: invalid blob size {size!r}"
        raise ReleaseVerifyError(msg)

    hex_digest = digest.removeprefix("sha256:")
    blob_path = oci_dir / "blobs" / "sha256" / hex_digest
    if blob_path.is_symlink() or not blob_path.is_file():
        msg = f"{label}: missing blob {blob_path.name}"
        raise ReleaseVerifyError(msg)
    actual_size = blob_path.stat().st_size
    if actual_size != size:
        msg = f"{label}: blob {digest} size is {actual_size}, expected {size}"
        raise ReleaseVerifyError(msg)
    actual_digest = f"sha256:{_sha256_file(blob_path)}"
    if actual_digest != digest:
        msg = f"{label}: blob digest mismatch (expected {digest}, actual {actual_digest})"
        raise ReleaseVerifyError(msg)
    return blob_path


def _validate_platform_variant(
    platform_name: str,
    raw_variant: object,
    *,
    label: str,
) -> str:
    """Validate an OCI platform `variant` field against the supported baseline for `platform_name`.

    Returns:
        Validated variant string (`""` if omitted).

    Raises:
        ReleaseVerifyError: If `variant` is not a string or is unsupported for `platform_name`.
    """
    if raw_variant is None:
        variant = ""
    elif isinstance(raw_variant, str):
        variant = raw_variant
    else:
        msg = f"{label}: invalid non-string platform variant {raw_variant!r}"
        raise ReleaseVerifyError(msg)

    allowed = _ALLOWED_PLATFORM_VARIANTS.get(platform_name)
    if allowed is not None and variant not in allowed:
        msg = (
            f"{label}: unsupported CPU variant {variant!r} for {platform_name} "
            f"(allowed: {sorted(allowed)})"
        )
        raise ReleaseVerifyError(msg)
    return variant


def _verify_platform_manifest(
    oci_dir: Path,
    descriptor: dict[str, object],
    *,
    platform_name: str,
) -> str:
    """Verify one platform image manifest blob plus its config and layer blobs.

    Returns:
        Verified `sha256:...` digest of the platform manifest.

    Raises:
        ReleaseVerifyError: If the manifest media type, config, or any layer blob is invalid.
    """
    media_type = descriptor.get("mediaType")
    if media_type not in _MANIFEST_MEDIA_TYPES:
        msg = f"platform {platform_name}: unexpected manifest mediaType {media_type!r}"
        raise ReleaseVerifyError(msg)
    manifest_blob = _verify_oci_blob(oci_dir, descriptor, label=f"manifest ({platform_name})")
    manifest = _read_json_object(manifest_blob, label=f"manifest ({platform_name})")

    config = manifest.get("config")
    if not isinstance(config, dict):
        msg = f"platform {platform_name}: manifest missing config descriptor"
        raise ReleaseVerifyError(msg)
    config_blob = _verify_oci_blob(
        oci_dir,
        {str(k): v for k, v in config.items()},
        label=f"config ({platform_name})",
    )
    config_obj = _read_json_object(config_blob, label=f"config ({platform_name})")
    cfg_os = config_obj.get("os")
    cfg_arch = config_obj.get("architecture")
    if not isinstance(cfg_os, str) or not isinstance(cfg_arch, str):
        msg = f"platform {platform_name}: config JSON missing string os/architecture"
        raise ReleaseVerifyError(msg)
    actual_platform = f"{cfg_os}/{cfg_arch}"
    if actual_platform != platform_name:
        msg = (
            f"platform {platform_name}: config JSON declares {actual_platform!r}, "
            f"expected {platform_name!r}"
        )
        raise ReleaseVerifyError(msg)
    cfg_variant = _validate_platform_variant(
        platform_name,
        config_obj.get("variant"),
        label=f"config ({platform_name})",
    )
    raw_desc_platform = descriptor.get("platform")
    desc_variant = (
        _validate_platform_variant(
            platform_name,
            raw_desc_platform.get("variant"),
            label=f"descriptor ({platform_name})",
        )
        if isinstance(raw_desc_platform, dict)
        else ""
    )
    if desc_variant and cfg_variant and cfg_variant != desc_variant:
        msg = (
            f"platform {platform_name}: config variant {cfg_variant!r} disagrees with "
            f"descriptor variant {desc_variant!r}"
        )
        raise ReleaseVerifyError(msg)

    layers = manifest.get("layers")
    if not isinstance(layers, list) or not layers:
        msg = f"platform {platform_name}: manifest must list at least one layer"
        raise ReleaseVerifyError(msg)
    for idx, raw_layer in enumerate(layers):
        if not isinstance(raw_layer, dict):
            msg = f"platform {platform_name}: layer {idx} must be an object"
            raise ReleaseVerifyError(msg)
        _verify_oci_blob(
            oci_dir,
            {str(k): v for k, v in raw_layer.items()},
            label=f"layer[{idx}] ({platform_name})",
        )
    return str(descriptor["digest"])


def _load_oci_index_descriptor(oci_dir: Path) -> tuple[str, list[object]]:
    """Read `oci-layout` and `index.json` and return `(index_digest, manifest_entries)`.

    Returns:
        Tuple of `(index_digest, index_manifests_list)`.

    Raises:
        ReleaseVerifyError: If layout metadata, top-level index, or index blob is invalid.
    """
    layout_doc = _read_json_object(oci_dir / "oci-layout", label="oci-layout")
    if layout_doc.get("imageLayoutVersion") != "1.0.0":
        msg = f"unsupported oci-layout version: {layout_doc.get('imageLayoutVersion')!r}"
        raise ReleaseVerifyError(msg)

    top_index = _read_json_object(oci_dir / "index.json", label="index.json")
    top_manifests = top_index.get("manifests")
    if not isinstance(top_manifests, list) or len(top_manifests) != 1:
        count = len(top_manifests) if isinstance(top_manifests, list) else 0
        msg = f"index.json must reference exactly 1 image index, found {count}"
        raise ReleaseVerifyError(msg)

    raw_index_desc = top_manifests[0]
    if not isinstance(raw_index_desc, dict):
        msg = "index.json manifests[0] must be a descriptor object"
        raise ReleaseVerifyError(msg)
    index_desc = {str(k): v for k, v in raw_index_desc.items()}
    if index_desc.get("mediaType") not in _INDEX_MEDIA_TYPES:
        msg = f"top-level OCI descriptor is not an image index: {index_desc.get('mediaType')!r}"
        raise ReleaseVerifyError(msg)

    index_blob = _verify_oci_blob(oci_dir, index_desc, label="OCI image index")
    index_doc = _read_json_object(index_blob, label="OCI image index")
    raw_entries = index_doc.get("manifests")
    if not isinstance(raw_entries, list):
        msg = "OCI image index missing manifests list"
        raise ReleaseVerifyError(msg)
    return str(index_desc["digest"]), raw_entries


def _parse_platform_entry(entry: object) -> tuple[str, dict[str, object]]:
    """Extract `(platform_name, descriptor)` from one OCI index manifest entry.

    Returns:
        Tuple of `("<os>/<arch>", descriptor_dict)`.

    Raises:
        ReleaseVerifyError: If the entry, platform fields, or CPU variant are invalid.
    """
    if not isinstance(entry, dict):
        msg = "OCI image index manifest entry must be an object"
        raise ReleaseVerifyError(msg)
    desc = {str(k): v for k, v in entry.items()}
    platform_obj = desc.get("platform")
    if not isinstance(platform_obj, dict):
        msg = "OCI image index manifest entry is missing 'platform'"
        raise ReleaseVerifyError(msg)
    os_name = platform_obj.get("os")
    arch = platform_obj.get("architecture")
    if not isinstance(os_name, str) or not isinstance(arch, str):
        msg = f"OCI manifest has invalid platform descriptor: {platform_obj!r}"
        raise ReleaseVerifyError(msg)
    platform_name = f"{os_name}/{arch}"
    _validate_platform_variant(
        platform_name,
        platform_obj.get("variant"),
        label=f"OCI index descriptor ({platform_name})",
    )
    return platform_name, desc


def _inspect_oci_layout_dir(
    oci_dir: Path,
    *,
    expected_platforms: tuple[str, ...],
    oci_tar_sha256: str = "",
) -> OciImageInspection:
    """Validate an OCI image layout directory holds one multi-arch index with exact platforms.

    Returns:
        `OciImageInspection` containing the verified index and per-platform digests.

    Raises:
        ReleaseVerifyError: If the OCI layout, index, platform set, or any blob is invalid.
    """
    index_digest, raw_entries = _load_oci_index_descriptor(oci_dir)
    if len(raw_entries) != len(expected_platforms):
        msg = (
            f"OCI image index manifest count mismatch: expected {len(expected_platforms)} "
            f"({list(expected_platforms)}), found {len(raw_entries)}"
        )
        raise ReleaseVerifyError(msg)

    platform_digests: dict[str, str] = {}
    for entry in raw_entries:
        platform_name, desc = _parse_platform_entry(entry)
        if platform_name in platform_digests:
            msg = f"duplicate platform in OCI image index: {platform_name!r}"
            raise ReleaseVerifyError(msg)
        platform_digests[platform_name] = _verify_platform_manifest(
            oci_dir,
            desc,
            platform_name=platform_name,
        )

    expected_set = set(expected_platforms)
    actual_set = set(platform_digests)
    if actual_set != expected_set:
        missing = sorted(expected_set - actual_set)
        extra = sorted(actual_set - expected_set)
        msg = f"OCI image platforms mismatch (missing={missing}, extra={extra})"
        raise ReleaseVerifyError(msg)

    return OciImageInspection(
        image_digest=index_digest,
        platform_digests=platform_digests,
        oci_tar_sha256=oci_tar_sha256,
    )


def _extract_validated_tar_member(
    archive: tarfile.TarFile,
    member: tarfile.TarInfo,
    dest_resolved: Path,
) -> None:
    """Validate one tar archive member and extract it strictly under `dest_resolved`.

    Raises:
        ReleaseVerifyError: If the member is non-regular, unsafe, or escapes `dest_resolved`.
    """
    if not (member.isfile() or member.isdir()):
        msg = f"OCI archive contains unsafe non-regular entry: {member.name!r}"
        raise ReleaseVerifyError(msg)
    if member.name.startswith("/") or "\\" in member.name or ".." in Path(member.name).parts:
        msg = f"OCI archive contains unsafe path: {member.name!r}"
        raise ReleaseVerifyError(msg)
    clean_name = member.name
    while clean_name.startswith("./"):
        clean_name = clean_name.removeprefix("./")
    if member.isdir():
        clean_name = clean_name.rstrip("/")
    if not clean_name or clean_name == ".":
        return
    target = (dest_resolved / clean_name).resolve()
    if not target.is_relative_to(dest_resolved):
        msg = f"OCI archive entry escapes destination: {member.name!r}"
        raise ReleaseVerifyError(msg)
    if member.isdir():
        target.mkdir(parents=True, exist_ok=True)
        return
    if target.exists():
        msg = f"OCI archive contains duplicate entry: {member.name!r}"
        raise ReleaseVerifyError(msg)
    target.parent.mkdir(parents=True, exist_ok=True)
    extracted = archive.extractfile(member)
    if extracted is None:
        msg = f"failed to extract OCI archive member: {member.name!r}"
        raise ReleaseVerifyError(msg)
    with extracted, target.open("wb") as dst:
        shutil.copyfileobj(extracted, dst)


def _extract_oci_archive_members(tar_path: Path, dest_resolved: Path) -> None:
    """Open `tar_path`, verify non-empty contents, and safely extract all members.

    Raises:
        ReleaseVerifyError: If the archive is empty or contains any unsafe entry.
    """
    with tarfile.open(tar_path, "r:*") as archive:
        members = archive.getmembers()
        if not members:
            msg = f"OCI archive is empty: {tar_path}"
            raise ReleaseVerifyError(msg)
        for member in members:
            _extract_validated_tar_member(archive, member, dest_resolved)


def _safe_extract_oci_tar(tar_path: Path, dest_dir: Path) -> None:
    """Extract an OCI tar archive into `dest_dir` after rejecting unsafe or non-regular entries.

    Raises:
        ReleaseVerifyError: If the archive is unreadable or contains unsafe or special entries.
    """
    try:
        _extract_oci_archive_members(tar_path, dest_dir.resolve())
    except (OSError, tarfile.TarError) as exc:
        msg = f"failed to read OCI archive {tar_path}: {exc}"
        raise ReleaseVerifyError(msg) from exc


def _cmd_oci_image(args: argparse.Namespace) -> int:
    """Validate a multi-arch OCI image directory or tar archive and emit verified digests.

    Returns:
        Zero on success.

    Raises:
        ReleaseVerifyError: If OCI layout verification or expected digest matching fails.
    """
    expected_platforms = tuple(
        part.strip() for part in args.expected_platforms.split(",") if part.strip()
    )
    if not expected_platforms:
        msg = "--expected-platforms must name at least one platform"
        raise ReleaseVerifyError(msg)

    if args.oci_tar is not None:
        tar_path = Path(args.oci_tar).resolve()
        if not tar_path.is_file():
            msg = f"OCI tar archive does not exist: {tar_path}"
            raise ReleaseVerifyError(msg)
        tar_sha = _sha256_file(tar_path)
        with tempfile.TemporaryDirectory(prefix="transect-firth-oci-") as tmp:
            extract_dir = Path(tmp)
            _safe_extract_oci_tar(tar_path, extract_dir)
            inspection = _inspect_oci_layout_dir(
                extract_dir,
                expected_platforms=expected_platforms,
                oci_tar_sha256=tar_sha,
            )
    else:
        oci_dir = Path(args.oci_dir).resolve()
        if not oci_dir.is_dir():
            msg = f"OCI layout directory does not exist: {oci_dir}"
            raise ReleaseVerifyError(msg)
        inspection = _inspect_oci_layout_dir(
            oci_dir,
            expected_platforms=expected_platforms,
        )

    if args.expected_digest is not None and inspection.image_digest != args.expected_digest:
        msg = (
            f"OCI image digest mismatch: expected {args.expected_digest}, "
            f"got {inspection.image_digest}"
        )
        raise ReleaseVerifyError(msg)

    outputs: dict[str, str] = {
        "image_digest": inspection.image_digest,
        "amd64_digest": inspection.platform_digests.get("linux/amd64", ""),
        "arm64_digest": inspection.platform_digests.get("linux/arm64", ""),
        "platform_count": str(len(inspection.platform_digests)),
    }
    if inspection.oci_tar_sha256:
        outputs["oci_tar_sha256"] = inspection.oci_tar_sha256
    _write_github_outputs(
        Path(args.github_output) if args.github_output is not None else None,
        outputs,
    )
    sys.stdout.write(
        f"verify_release oci-image: index={inspection.image_digest} "
        f"platforms={sorted(inspection.platform_digests)}\n",
    )
    return 0


def _validate_summary_digests(args: argparse.Namespace) -> None:
    """Validate image and distribution SHA-256 digest arguments for `summary`.

    Raises:
        ReleaseVerifyError: If any digest argument has an invalid format.
    """
    for label, digest in (
        ("image-digest", str(args.image_digest)),
        ("amd64-digest", str(args.amd64_digest)),
        ("arm64-digest", str(args.arm64_digest)),
    ):
        if not _SHA256_DIGEST_RE.fullmatch(digest):
            msg = f"invalid --{label}: {digest!r}"
            raise ReleaseVerifyError(msg)
    for label, hex_val in (
        ("wheel-sha256", str(args.wheel_sha256)),
        ("sdist-sha256", str(args.sdist_sha256)),
    ):
        if not _SHA256_HEX_RE.fullmatch(hex_val):
            msg = f"invalid --{label}: {hex_val!r}"
            raise ReleaseVerifyError(msg)


def _validate_summary_metadata(args: argparse.Namespace, *, publish: bool) -> None:
    """Validate version, commit SHA, ref, and distribution filenames for `summary`.

    Raises:
        ReleaseVerifyError: If metadata or publish-mode version/ref invariants fail.
    """
    version = str(args.version)
    if not _SEMVER_RE.fullmatch(version):
        msg = f"invalid --version: {version!r}"
        raise ReleaseVerifyError(msg)
    if publish and version == "0.0.0":
        msg = "refusing publish: placeholder version 0.0.0 cannot be released"
        raise ReleaseVerifyError(msg)
    commit = str(args.commit)
    if not _COMMIT_SHA_RE.fullmatch(commit):
        msg = f"invalid --commit: {commit!r}"
        raise ReleaseVerifyError(msg)
    ref = str(args.ref)
    if publish and ref != f"refs/tags/v{version}":
        msg = f"refusing publish: --ref {ref!r} does not match refs/tags/v{version}"
        raise ReleaseVerifyError(msg)
    expected_wheel = f"transect_firth-{version}-py3-none-any.whl"
    expected_sdist = f"transect_firth-{version}.tar.gz"
    if str(args.wheel_name) != expected_wheel:
        msg = f"unexpected --wheel-name {args.wheel_name!r}, expected {expected_wheel!r}"
        raise ReleaseVerifyError(msg)
    if str(args.sdist_name) != expected_sdist:
        msg = f"unexpected --sdist-name {args.sdist_name!r}, expected {expected_sdist!r}"
        raise ReleaseVerifyError(msg)


def _validate_summary_inputs(args: argparse.Namespace) -> bool:
    """Validate final artefact counts, digests, and guard verdicts before summary/publish.

    Returns:
        `True` if publishing is authorized, `False` for dry-run.

    Raises:
        ReleaseVerifyError: If any count, digest, or publish-mode invariant fails.
    """
    raw_publish = str(args.publish)
    if raw_publish not in {"true", "false"}:
        msg = f"--publish must be 'true' or 'false', got {raw_publish!r}"
        raise ReleaseVerifyError(msg)
    publish = raw_publish == "true"

    if args.dist_count != EXPECTED_DIST_COUNT:
        msg = f"expected {EXPECTED_DIST_COUNT} Python distributions, got {args.dist_count}"
        raise ReleaseVerifyError(msg)
    if args.platform_count != EXPECTED_PLATFORM_COUNT:
        msg = f"expected {EXPECTED_PLATFORM_COUNT} image platforms, got {args.platform_count}"
        raise ReleaseVerifyError(msg)

    _validate_summary_metadata(args, publish=publish)
    _validate_summary_digests(args)
    if publish and args.main_status != "on_main":
        msg = f"refusing publish: main guard status is {args.main_status!r}"
        raise ReleaseVerifyError(msg)
    if publish and args.changelog_status != "present":
        msg = f"refusing publish: changelog guard status is {args.changelog_status!r}"
        raise ReleaseVerifyError(msg)
    return publish


def _render_dry_run_summary(args: argparse.Namespace) -> str:
    """Render the Markdown dry-run summary listing all subjects and digests to be attested.

    Returns:
        Markdown document suitable for `$GITHUB_STEP_SUMMARY`.
    """
    return (
        "## Release dry run — nothing published or attested\n\n"
        f"- **Version:** `{args.version}`\n"
        f"- **Ref:** `{args.ref}`\n"
        f"- **Commit:** `{args.commit}`\n"
        f"- **`main` guard:** `{args.main_status}`\n"
        f"- **`CHANGELOG.md` guard:** `{args.changelog_status}`\n"
        f"- **Artefacts verified:** 1 multi-arch OCI image "
        f"(`{args.platform_count}` platforms: `linux/amd64`, `linux/arm64`) + "
        f"`{args.dist_count}` Python distributions (wheel + source distribution)\n\n"
        "### Attestation subjects and digests (skipped in dry run)\n\n"
        "| Subject | Artefact | Digest (SHA-256) | Target in real release |\n"
        "| --- | --- | --- | --- |\n"
        f"| `{args.image_name}` | OCI image index (`linux/amd64`, `linux/arm64`) | "
        f"`{args.image_digest}` | GHCR + GitHub attestation store |\n"
        f"| `{args.wheel_name}` | Python wheel | `sha256:{args.wheel_sha256}` | "
        "GitHub attestation store |\n"
        f"| `{args.sdist_name}` | Python source distribution | `sha256:{args.sdist_sha256}` | "
        "GitHub attestation store |\n\n"
        "Platform image manifests inside the OCI index:\n\n"
        f"- `linux/amd64`: `{args.amd64_digest}`\n"
        f"- `linux/arm64`: `{args.arm64_digest}`\n\n"
        "Attestation is skipped in dry runs because `actions/attest-build-provenance` writes "
        "signed provenance bundles to GitHub's public attestation store and the Sigstore Rekor "
        "transparency log (permanent, append-only) and requires `id-token: write` and "
        "`attestations: write`.\n"
    )


def _cmd_summary(args: argparse.Namespace) -> int:
    """Enforce final artefact counts/digests and write the dry-run attestation summary.

    Returns:
        Zero on success.
    """
    publish = _validate_summary_inputs(args)
    if not publish and args.step_summary is not None:
        summary_path = Path(args.step_summary)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        with summary_path.open("a", encoding="utf-8") as fh:
            fh.write(_render_dry_run_summary(args))

    _write_github_outputs(
        Path(args.github_output) if args.github_output is not None else None,
        {"publish": "true" if publish else "false"},
    )
    sys.stdout.write(
        f"verify_release summary: publish={'true' if publish else 'false'} "
        f"dist_count={args.dist_count} platform_count={args.platform_count} "
        f"image={args.image_digest}\n",
    )
    return 0


def _write_docker_load_tar(
    oci_dir: Path,
    manifest_digest: str,
    *,
    tag: str,
    out_tar: Path,
) -> None:
    """Pack one verified OCI platform manifest into a Docker `docker load` tarball.

    Raises:
        ReleaseVerifyError: If the manifest lacks a config or layer list.
    """
    manifest_path = oci_dir / "blobs" / "sha256" / manifest_digest.removeprefix("sha256:")
    manifest = _read_json_object(manifest_path, label="platform manifest")
    config = manifest.get("config")
    layers = manifest.get("layers")
    if not isinstance(config, dict) or not isinstance(layers, list) or not layers:
        msg = f"manifest {manifest_digest} is missing config or layers"
        raise ReleaseVerifyError(msg)

    config_hex = str(config["digest"]).removeprefix("sha256:")
    config_arc = f"blobs/sha256/{config_hex}"
    layer_arcs: list[str] = []
    for raw_layer in layers:
        if not isinstance(raw_layer, dict):
            msg = f"manifest {manifest_digest} contains non-object layer entry"
            raise ReleaseVerifyError(msg)
        layer_hex = str(raw_layer["digest"]).removeprefix("sha256:")
        layer_arcs.append(f"blobs/sha256/{layer_hex}")

    docker_manifest = json.dumps(
        [{"Config": config_arc, "RepoTags": [tag], "Layers": layer_arcs}],
        sort_keys=True,
    ).encode("utf-8")

    out_tar.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_tar, "w") as archive:
        manifest_info = tarfile.TarInfo(name="manifest.json")
        manifest_info.size = len(docker_manifest)
        manifest_info.mode = 0o644
        archive.addfile(manifest_info, io.BytesIO(docker_manifest))
        for rel in (config_arc, *layer_arcs):
            archive.add(oci_dir / rel, arcname=rel, recursive=False)


def _cmd_export_docker_load(args: argparse.Namespace) -> int:
    """Export one verified platform from a multi-arch OCI tarball into a `docker load` tarball.

    Returns:
        Zero on success.

    Raises:
        ReleaseVerifyError: If the OCI archive is invalid or lacks the requested platform.
    """
    tar_path = Path(args.oci_tar).resolve()
    if not tar_path.is_file():
        msg = f"OCI tar archive does not exist: {tar_path}"
        raise ReleaseVerifyError(msg)
    expected_platforms = tuple(
        part.strip() for part in args.expected_platforms.split(",") if part.strip()
    )
    if args.platform not in expected_platforms:
        msg = f"requested platform {args.platform!r} is not in {list(expected_platforms)}"
        raise ReleaseVerifyError(msg)

    with tempfile.TemporaryDirectory(prefix="transect-firth-docker-load-") as tmp:
        extract_dir = Path(tmp)
        _safe_extract_oci_tar(tar_path, extract_dir)
        inspection = _inspect_oci_layout_dir(extract_dir, expected_platforms=expected_platforms)
        manifest_digest = inspection.platform_digests[args.platform]
        out_tar = Path(args.out_tar).resolve()
        _write_docker_load_tar(extract_dir, manifest_digest, tag=args.tag, out_tar=out_tar)

    sys.stdout.write(
        f"verify_release export-docker-load: {args.platform} ({manifest_digest}) -> "
        f"{args.out_tar} (tag {args.tag})\n",
    )
    return 0


def _add_summary_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the `summary` subcommand and its arguments on `sub`."""
    sum_p = sub.add_parser("summary", help="Verify final artefact counts and write summary.")
    sum_p.add_argument("--image-name", default=DEFAULT_IMAGE_NAME)
    sum_p.add_argument("--version", required=True)
    sum_p.add_argument("--commit", required=True)
    sum_p.add_argument("--ref", required=True)
    sum_p.add_argument("--publish", required=True)
    sum_p.add_argument("--main-status", required=True)
    sum_p.add_argument("--changelog-status", required=True)
    sum_p.add_argument("--dist-count", type=int, required=True)
    sum_p.add_argument("--platform-count", type=int, required=True)
    sum_p.add_argument("--wheel-name", required=True)
    sum_p.add_argument("--wheel-sha256", required=True)
    sum_p.add_argument("--sdist-name", required=True)
    sum_p.add_argument("--sdist-sha256", required=True)
    sum_p.add_argument("--image-digest", required=True)
    sum_p.add_argument("--amd64-digest", required=True)
    sum_p.add_argument("--arm64-digest", required=True)
    sum_p.add_argument("--step-summary")
    sum_p.add_argument("--github-output")


def _build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for `scripts/verify_release.py`.

    Returns:
        Configured `ArgumentParser` with `verify`, `dist`, `oci-image`, `export-docker-load`,
        and `summary` commands.
    """
    parser = argparse.ArgumentParser(
        description="Verify release triggers, guards, artefact counts, and dry-run summary.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    verify_p = sub.add_parser("verify", help="Verify trigger mode, tag, main ancestry, changelog.")
    verify_p.add_argument("--repo-root", default=str(REPO_ROOT))
    verify_p.add_argument("--event-name", required=True)
    verify_p.add_argument("--ref-type", required=True)
    verify_p.add_argument("--ref", required=True)
    verify_p.add_argument("--ref-name", required=True)
    verify_p.add_argument("--publish-input", default="")
    verify_p.add_argument("--publish-enabled", default="")
    verify_p.add_argument("--commit", default="HEAD")
    verify_p.add_argument("--main-ref", default="origin/main")
    verify_p.add_argument("--write-notes")
    verify_p.add_argument("--github-output")

    dist_p = sub.add_parser("dist", help="Verify wheel and sdist count, filenames, and digests.")
    dist_p.add_argument("--repo-root", default=str(REPO_ROOT))
    dist_p.add_argument("--dist-dir", required=True)
    dist_p.add_argument("--expected-version")
    dist_p.add_argument("--github-output")

    oci_p = sub.add_parser("oci-image", help="Verify multi-arch OCI layout platforms and digests.")
    oci_src = oci_p.add_mutually_exclusive_group(required=True)
    oci_src.add_argument("--oci-dir")
    oci_src.add_argument("--oci-tar")
    oci_p.add_argument("--expected-platforms", default=",".join(DEFAULT_PLATFORMS))
    oci_p.add_argument("--expected-digest")
    oci_p.add_argument("--github-output")

    exp_p = sub.add_parser(
        "export-docker-load",
        help="Export one verified platform from a multi-arch OCI tar for `docker load`.",
    )
    exp_p.add_argument("--oci-tar", required=True)
    exp_p.add_argument("--platform", required=True)
    exp_p.add_argument("--tag", required=True)
    exp_p.add_argument("--out-tar", required=True)
    exp_p.add_argument("--expected-platforms", default=",".join(DEFAULT_PLATFORMS))

    _add_summary_subparser(sub)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the requested release verification subcommand.

    Returns:
        Zero if verification succeeded, or 1 if any guard failed.
    """
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    handlers = {
        "verify": _cmd_verify,
        "dist": _cmd_dist,
        "oci-image": _cmd_oci_image,
        "export-docker-load": _cmd_export_docker_load,
        "summary": _cmd_summary,
    }
    try:
        return handlers[args.command](args)
    except ReleaseVerifyError as exc:
        sys.stderr.write(f"verify_release: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
