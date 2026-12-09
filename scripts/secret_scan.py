# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Scan tracked, staged, index, and non-ignored untracked files for secrets before checks run."""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BATCH_SIZE = 200
SECRET_HOOK_IDS = ("gitleaks", "detect-private-key")
SCOPE_ENV_VAR = "TRANSECT_FIRTH_HOOK_SCOPE"
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})
_SHA256_HEX_LEN = 64
_STAGE_META_MIN_FIELDS = 3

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

_CONFLICTING_ENV_VARS: tuple[str, ...] = (
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "GITLEAKS_CONFIG",
    "GITLEAKS_CONFIG_TOML",
    "TRANSECT_FIRTH_HOOK_SCOPE",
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
)


def _require_executable(name: str) -> str:
    """Resolve an executable on PATH.

    Returns:
        Absolute path to the requested executable.

    Raises:
        RuntimeError: If the executable cannot be found.
    """
    resolved = shutil.which(name)
    if resolved is None:
        msg = f"secret-scan: executable not found: {name}"
        raise RuntimeError(msg)
    return str(Path(resolved).absolute())


def _resolve_prek() -> str:
    """Resolve `prek` from the current Python environment before falling back to PATH.

    Returns:
        Absolute path to the `prek` executable.
    """
    sibling = Path(sys.executable).parent / "prek"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    return _require_executable("prek")


def _git_env(*, preserve_repo_env: bool = False) -> dict[str, str]:
    """Build a Git environment, optionally preserving active hook `GIT_*` overrides.

    Returns:
        Copy of `os.environ` for inspecting either the active repository or an isolated temp repo.
    """
    env = os.environ.copy()
    if not preserve_repo_env:
        for var in _GIT_REPO_ENV_VARS:
            env.pop(var, None)
    return env


def _prek_env(repo_root: Path) -> dict[str, str]:
    """Build an isolated offline environment for running secret-scanning `prek` hooks.

    Returns:
        Environment dict pinned to `repo_root/.venv`, `UV_OFFLINE=1`, and no gitleaks overrides.
    """
    env = _git_env(preserve_repo_env=False)
    for var in _CONFLICTING_ENV_VARS:
        env.pop(var, None)
    env["UV_PROJECT_ENVIRONMENT"] = str(repo_root / ".venv")
    env["UV_OFFLINE"] = "1"
    return env


def _run_git(
    git_bin: str,
    cwd: Path,
    *args: str,
    preserve_repo_env: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    """Run a git command with either isolated or active-hook repository env vars.

    Returns:
        Completed process with captured raw bytes.
    """
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, *args],
        cwd=cwd,
        env=_git_env(preserve_repo_env=preserve_repo_env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )


def _repo_root(git_bin: str, cwd: Path, *, preserve_repo_env: bool = False) -> Path:
    """Return the top-level directory of the current git worktree.

    Returns:
        Absolute path to the worktree root.

    Raises:
        RuntimeError: If `cwd` is not inside a git worktree.
    """
    result = _run_git(
        git_bin,
        cwd,
        "rev-parse",
        "--show-toplevel",
        preserve_repo_env=preserve_repo_env,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        msg = f"secret-scan: not inside a git worktree: {detail}"
        raise RuntimeError(msg)
    return Path(os.fsdecode(result.stdout.rstrip(b"\r\n")))


def _list_candidate_files(git_bin: str, repo_root: Path) -> list[str]:
    """List tracked, staged, and non-ignored untracked regular files relative to `repo_root`.

    Returns:
        Sorted list of candidate file paths relative to `repo_root`.

    Raises:
        RuntimeError: If `git ls-files` fails.
    """
    # Honour only the repository's root .gitignore, matching scripts/check.py so nested
    # .gitignore files, core.excludesFile, or .git/info/exclude cannot hide secrets.
    ls_args = [
        "-c",
        f"core.excludesFile={os.devnull}",
        "ls-files",
        "-z",
        "--cached",
        "--others",
    ]
    root_gitignore = repo_root / ".gitignore"
    if root_gitignore.is_file():
        ls_args.append(f"--exclude-from={root_gitignore}")

    result = _run_git(git_bin, repo_root, *ls_args)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        msg = f"secret-scan: failed to list repository files: {detail}"
        raise RuntimeError(msg)

    raw_entries = sorted(
        {os.fsdecode(entry) for entry in result.stdout.split(b"\x00") if entry},
    )
    candidates: list[str] = []
    for raw_path in raw_entries:
        full = repo_root / raw_path
        if not full.is_symlink() and full.is_file():
            candidates.append(raw_path)
    return candidates


def _git_blob_oid(path: Path, *, use_sha256: bool) -> str | None:
    """Compute the exact Git blob object ID of an on-disk regular file.

    Returns:
        Hex Git blob OID string, or `None` if `path` is missing, a symlink, or unreadable.
    """
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    header = f"blob {len(data)}\0".encode("ascii")
    digest = hashlib.sha256() if use_sha256 else hashlib.sha1(usedforsecurity=False)
    digest.update(header)
    digest.update(data)
    return digest.hexdigest()


def _read_regular_index_entries(
    git_bin: str,
    repo_root: Path,
    *,
    preserve_repo_env: bool = False,
) -> list[tuple[str, str, str]]:
    """Enumerate all regular-file `(rel_path, stage, oid)` entries in the active Git index.

    Returns:
        Sorted list of `(relative_path, stage, blob_oid)` triples for regular index entries.

    Raises:
        RuntimeError: If `git ls-files --stage` fails.
    """
    stage_proc = _run_git(
        git_bin,
        repo_root,
        "ls-files",
        "-z",
        "--stage",
        preserve_repo_env=preserve_repo_env,
    )
    if stage_proc.returncode != 0:
        detail = stage_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"secret-scan: failed to inspect git index: {detail}"
        raise RuntimeError(msg)

    entries: list[tuple[str, str, str]] = []
    for entry in stage_proc.stdout.split(b"\x00"):
        if not entry:
            continue
        meta_bytes, sep, path_bytes = entry.partition(b"\t")
        if not sep:
            continue
        parts = meta_bytes.decode("ascii", errors="replace").split()
        if len(parts) < _STAGE_META_MIN_FIELDS or parts[0] not in _REGULAR_FILE_MODES:
            continue
        entries.append((os.fsdecode(path_bytes), parts[2], parts[1]))
    return sorted(entries)


def _list_differing_index_blobs(
    git_bin: str,
    repo_root: Path,
    worktree_files: set[str],
) -> list[tuple[str, str, str]]:
    """Enumerate all regular-file index blobs whose bytes differ from the scanned worktree files.

    Enumerates `git ls-files -z --stage` directly rather than `git diff` so entries marked
    `assume-unchanged` or `skip-worktree` and merge-conflict stages are never skipped.

    Returns:
        Sorted list of `(relative_path, stage, blob_oid)` triples needing index-blob scanning.
    """
    blobs: list[tuple[str, str, str]] = []
    for rel_path, stage, oid in _read_regular_index_entries(git_bin, repo_root):
        if stage == "0" and rel_path in worktree_files:
            disk_oid = _git_blob_oid(
                repo_root / rel_path,
                use_sha256=(len(oid) == _SHA256_HEX_LEN),
            )
            if disk_oid == oid:
                continue
        blobs.append((rel_path, stage, oid))
    return blobs


def _list_staged_commit_paths(
    git_bin: str,
    repo_root: Path,
    index_entries: list[tuple[str, str, str]],
) -> set[str]:
    """Return repo-relative paths added or modified in the active commit index.

    Respects `GIT_INDEX_FILE` / `GIT_DIR` and handles unborn `HEAD` (initial commits).

    Returns:
        Set of repo-relative paths staged for addition, copy, modification, or rename.

    Raises:
        RuntimeError: If `git diff --cached` fails on a repository with a valid `HEAD`.
    """
    head_proc = _run_git(
        git_bin,
        repo_root,
        "rev-parse",
        "--verify",
        "HEAD",
        preserve_repo_env=True,
    )
    if head_proc.returncode != 0:
        return {rel_path for rel_path, _, _ in index_entries}

    diff_proc = _run_git(
        git_bin,
        repo_root,
        "diff",
        "--cached",
        "--name-only",
        "--diff-filter=ACMR",
        "-z",
        preserve_repo_env=True,
    )
    if diff_proc.returncode != 0:
        detail = diff_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"secret-scan: failed to list staged index changes: {detail}"
        raise RuntimeError(msg)
    return {os.fsdecode(entry) for entry in diff_proc.stdout.split(b"\x00") if entry}


def _list_active_index_blobs_for_hook(
    git_bin: str,
    repo_root: Path,
) -> list[tuple[str, str, str]]:
    """Select active-index blobs that must be scanned by the `staged-secret-scan` hook.

    During commits (`TRANSECT_FIRTH_HOOK_SCOPE=staged` or active `GIT_INDEX_FILE`), selects
    every staged regular-file blob from the active index plus any conflict stage or index blob
    whose bytes differ from the working tree. Outside commits (e.g. `just lint`), selects only
    conflict stages or index blobs whose bytes differ from disk.

    Returns:
        Sorted list of `(relative_path, stage, blob_oid)` triples to materialize and scan.
    """
    index_entries = _read_regular_index_entries(git_bin, repo_root, preserve_repo_env=True)
    scope = os.environ.get(SCOPE_ENV_VAR, "").strip()
    in_commit_scope = scope == "staged" or bool(os.environ.get("GIT_INDEX_FILE"))
    staged_paths = (
        _list_staged_commit_paths(git_bin, repo_root, index_entries) if in_commit_scope else set()
    )

    blobs: list[tuple[str, str, str]] = []
    for rel_path, stage, oid in index_entries:
        if stage != "0" or rel_path in staged_paths:
            blobs.append((rel_path, stage, oid))
            continue
        disk_oid = _git_blob_oid(
            repo_root / rel_path,
            use_sha256=(len(oid) == _SHA256_HEX_LEN),
        )
        if disk_oid != oid:
            blobs.append((rel_path, stage, oid))
    return blobs


def _run_hooks_over_files(
    prek_bin: str,
    config_path: Path,
    cwd: Path,
    env: dict[str, str],
    files: list[str],
) -> int:
    """Run all secret-scanning `prek` hooks in explicit single-config mode over `files`.

    Returns:
        Zero if all hooks pass, or the first non-zero hook exit code.
    """
    for hook_id in SECRET_HOOK_IDS:
        for start in range(0, len(files), BATCH_SIZE):
            batch = [
                f"./{path}" if path.startswith("-") else path
                for path in files[start : start + BATCH_SIZE]
            ]
            proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved prek executable, explicit config and file batch, no shell
                [prek_bin, "run", "--config", str(config_path), hook_id, "--files", *batch],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            if proc.returncode != 0:
                return proc.returncode
    return 0


def _scan_index_blobs(  # ruff: ignore[too-many-arguments]  explicit paths, env, and repo-env flag
    git_bin: str,
    prek_bin: str,
    repo_root: Path,
    env: dict[str, str],
    index_blobs: list[tuple[str, str, str]],
    *,
    preserve_repo_env: bool = False,
) -> int:
    """Materialize differing index blobs outside the repo and scan them with an external policy.

    The root `.pre-commit-config.yaml` policy is copied outside `tmp_repo` so staged blobs
    (including a modified root or nested `.pre-commit-config.yaml`) can never overwrite or
    shadow the scanning policy.

    Returns:
        Zero if all index blobs pass, or a non-zero exit code on detection or error.

    Raises:
        RuntimeError: If staging setup or `git cat-file` fails.
    """
    config_src = repo_root / ".pre-commit-config.yaml"
    if not config_src.is_file():
        msg = "secret-scan: missing .pre-commit-config.yaml"
        raise RuntimeError(msg)

    with tempfile.TemporaryDirectory(prefix="transect-firth-staged-scan-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        policy_copy = tmp_root / "policy.yaml"
        policy_copy.write_bytes(config_src.read_bytes())

        tmp_repo = tmp_root / "repo"
        tmp_repo.mkdir()
        init_proc = _run_git(git_bin, tmp_repo, "init", "--quiet", preserve_repo_env=False)
        if init_proc.returncode != 0:
            detail = init_proc.stderr.decode("utf-8", errors="replace").strip()
            msg = f"secret-scan: failed to initialize staged-blob scan dir: {detail}"
            raise RuntimeError(msg)

        materialized: list[str] = []
        for rel_path, stage, oid in index_blobs:
            cat_proc = _run_git(
                git_bin,
                repo_root,
                "cat-file",
                "blob",
                oid,
                preserve_repo_env=preserve_repo_env,
            )
            if cat_proc.returncode != 0:
                detail = cat_proc.stderr.decode("utf-8", errors="replace").strip()
                msg = (
                    f"secret-scan: failed to read index blob {rel_path} (stage {stage}): {detail}"
                )
                raise RuntimeError(msg)
            target_rel = rel_path if stage == "0" else f"__git_stage_{stage}__/{rel_path}"
            dest = tmp_repo / target_rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(cat_proc.stdout)
            materialized.append(target_rel)

        return _run_hooks_over_files(prek_bin, policy_copy, tmp_repo, env, materialized)


def _prepare_scan_inputs() -> tuple[
    str,
    str,
    Path,
    Path,
    list[str],
    list[tuple[str, str, str]],
]:
    """Resolve tools, root config, worktree candidates, and differing index blobs.

    Returns:
        Tuple of `(git_bin, prek_bin, repo_root, config_path, worktree_files, index_blobs)`.

    Raises:
        RuntimeError: If tools, worktree, root config, or Git index inspection fail.
    """
    git_bin = _require_executable("git")
    prek_bin = _resolve_prek()
    repo_root = _repo_root(git_bin, Path.cwd())
    config_path = repo_root / ".pre-commit-config.yaml"
    if not config_path.is_file():
        msg = "secret-scan: missing .pre-commit-config.yaml"
        raise RuntimeError(msg)
    files = _list_candidate_files(git_bin, repo_root)
    index_blobs = _list_differing_index_blobs(git_bin, repo_root, set(files))
    return (git_bin, prek_bin, repo_root, config_path, files, index_blobs)


def _prepare_staged_index_inputs() -> tuple[
    str,
    str,
    Path,
    list[tuple[str, str, str]],
]:
    """Resolve tools, repo root, and active-index blobs for `--staged-index` mode.

    Returns:
        Tuple of `(git_bin, prek_bin, repo_root, index_blobs)`.

    Raises:
        RuntimeError: If tools, worktree, root config, or active-index inspection fail.
    """
    git_bin = _require_executable("git")
    prek_bin = _resolve_prek()
    repo_root = _repo_root(git_bin, Path.cwd(), preserve_repo_env=True)
    if not (repo_root / ".pre-commit-config.yaml").is_file():
        msg = "secret-scan: missing .pre-commit-config.yaml"
        raise RuntimeError(msg)
    index_blobs = _list_active_index_blobs_for_hook(git_bin, repo_root)
    return (git_bin, prek_bin, repo_root, index_blobs)


def _run_staged_index_mode() -> int:
    """Scan staged and differing blobs from the active Git index (respecting `GIT_INDEX_FILE`).

    Returns:
        Zero if all scanned index blobs pass, or a non-zero exit code on detection or setup error.
    """
    try:
        git_bin, prek_bin, repo_root, index_blobs = _prepare_staged_index_inputs()
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    if not index_blobs:
        return 0
    try:
        return _scan_index_blobs(
            git_bin,
            prek_bin,
            repo_root,
            _prek_env(repo_root),
            index_blobs,
            preserve_repo_env=True,
        )
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scan worktree and Git index blobs for secrets with redacted output.",
    )
    parser.add_argument(
        "--staged-index",
        action="store_true",
        help="Scan staged and differing blobs from the active index (respects GIT_INDEX_FILE).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run redacted `gitleaks` and `detect-private-key` hooks over worktree and index blobs.

    Returns:
        Zero if no secrets are found, or a non-zero exit code on detection or setup error.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    if args.staged_index:
        return _run_staged_index_mode()

    try:
        git_bin, prek_bin, repo_root, config_path, files, index_blobs = _prepare_scan_inputs()
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    env = _prek_env(repo_root)
    if files:
        worktree_rc = _run_hooks_over_files(prek_bin, config_path, repo_root, env, files)
        if worktree_rc != 0:
            return worktree_rc

    if index_blobs:
        try:
            return _scan_index_blobs(git_bin, prek_bin, repo_root, env, index_blobs)
        except RuntimeError as exc:
            sys.stderr.write(f"{exc}\n")
            return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
