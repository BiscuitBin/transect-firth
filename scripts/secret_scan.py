# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Scan tracked, staged, and non-ignored untracked files for secrets before other checks run."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BATCH_SIZE = 200
SECRET_HOOK_IDS = ("gitleaks", "detect-private-key")
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})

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


def _git_env() -> dict[str, str]:
    """Build an environment stripped of repo- and index-redirecting `GIT_*` overrides.

    Returns:
        Copy of `os.environ` safe for inspecting the current worktree with Git.
    """
    env = os.environ.copy()
    for var in _GIT_REPO_ENV_VARS:
        env.pop(var, None)
    return env


def _prek_env(repo_root: Path) -> dict[str, str]:
    """Build an isolated offline environment for running secret-scanning `prek` hooks.

    Returns:
        Environment dict pinned to `repo_root/.venv`, `UV_OFFLINE=1`, and no gitleaks overrides.
    """
    env = _git_env()
    for var in _CONFLICTING_ENV_VARS:
        env.pop(var, None)
    env["UV_PROJECT_ENVIRONMENT"] = str(repo_root / ".venv")
    env["UV_OFFLINE"] = "1"
    return env


def _run_git(git_bin: str, cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run a git command with isolated repository environment variables.

    Returns:
        Completed process with captured raw bytes.
    """
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, *args],
        cwd=cwd,
        env=_git_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )


def _repo_root(git_bin: str, cwd: Path) -> Path:
    """Return the top-level directory of the current git worktree.

    Returns:
        Absolute path to the worktree root.

    Raises:
        RuntimeError: If `cwd` is not inside a git worktree.
    """
    result = _run_git(git_bin, cwd, "rev-parse", "--show-toplevel")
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


def _list_differing_staged_blobs(git_bin: str, repo_root: Path) -> list[tuple[str, str]]:
    """Find staged regular-file blobs that differ from or are absent in the working tree.

    Returns:
        Sorted list of `(relative_path, blob_oid)` pairs for differing staged entries.

    Raises:
        RuntimeError: If Git index inspection fails.
    """
    diff_proc = _run_git(
        git_bin,
        repo_root,
        "diff",
        "--name-only",
        "-z",
        "--no-ext-diff",
        "--no-textconv",
    )
    if diff_proc.returncode != 0:
        detail = diff_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"secret-scan: failed to diff index against worktree: {detail}"
        raise RuntimeError(msg)

    dirty_paths = {os.fsdecode(entry) for entry in diff_proc.stdout.split(b"\x00") if entry}
    if not dirty_paths:
        return []

    stage_proc = _run_git(git_bin, repo_root, "ls-files", "-z", "--stage")
    if stage_proc.returncode != 0:
        detail = stage_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"secret-scan: failed to inspect git index: {detail}"
        raise RuntimeError(msg)

    blobs: dict[str, str] = {}
    for entry in stage_proc.stdout.split(b"\x00"):
        if not entry:
            continue
        meta_bytes, sep, path_bytes = entry.partition(b"\t")
        if not sep:
            continue
        rel_path = os.fsdecode(path_bytes)
        if rel_path not in dirty_paths:
            continue
        parts = meta_bytes.decode("ascii", errors="replace").split()
        if len(parts) >= 2 and parts[0] in _REGULAR_FILE_MODES:  # ruff: ignore[magic-value-comparison]  mode and object id fields in git ls-files --stage
            blobs[rel_path] = parts[1]
    return sorted(blobs.items())


def _run_hooks_over_files(
    prek_bin: str,
    cwd: Path,
    env: dict[str, str],
    files: list[str],
) -> int:
    """Run all secret-scanning `prek` hooks over `files` in bounded batches.

    Returns:
        Zero if all hooks pass, or the first non-zero hook exit code.
    """
    for hook_id in SECRET_HOOK_IDS:
        for start in range(0, len(files), BATCH_SIZE):
            batch = [
                f"./{path}" if path.startswith("-") else path
                for path in files[start : start + BATCH_SIZE]
            ]
            proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved prek executable, file batch args, no shell
                [prek_bin, "run", hook_id, "--files", *batch],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            if proc.returncode != 0:
                return proc.returncode
    return 0


def _scan_staged_blobs(
    git_bin: str,
    prek_bin: str,
    repo_root: Path,
    env: dict[str, str],
    staged_blobs: list[tuple[str, str]],
) -> int:
    """Materialize differing staged blobs outside the repo and scan them with the repo's hooks.

    Returns:
        Zero if all staged blobs pass, or a non-zero exit code on detection or error.

    Raises:
        RuntimeError: If staging setup or `git cat-file` fails.
    """
    config_src = repo_root / ".pre-commit-config.yaml"
    if not config_src.is_file():
        msg = "secret-scan: missing .pre-commit-config.yaml"
        raise RuntimeError(msg)

    with tempfile.TemporaryDirectory(prefix="transect-firth-staged-scan-") as tmp_dir:
        tmp_repo = Path(tmp_dir)
        init_proc = _run_git(git_bin, tmp_repo, "init", "--quiet")
        if init_proc.returncode != 0:
            detail = init_proc.stderr.decode("utf-8", errors="replace").strip()
            msg = f"secret-scan: failed to initialize staged-blob scan dir: {detail}"
            raise RuntimeError(msg)
        (tmp_repo / ".pre-commit-config.yaml").write_bytes(config_src.read_bytes())

        materialized: list[str] = []
        for rel_path, oid in staged_blobs:
            cat_proc = _run_git(git_bin, repo_root, "cat-file", "blob", oid)
            if cat_proc.returncode != 0:
                detail = cat_proc.stderr.decode("utf-8", errors="replace").strip()
                msg = f"secret-scan: failed to read staged blob {rel_path}: {detail}"
                raise RuntimeError(msg)
            dest = tmp_repo / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(cat_proc.stdout)
            materialized.append(rel_path)

        return _run_hooks_over_files(prek_bin, tmp_repo, env, materialized)


def main() -> int:
    """Run redacted `gitleaks` and `detect-private-key` hooks over worktree and staged files.

    Returns:
        Zero if no secrets are found, or a non-zero exit code on detection or setup error.
    """
    try:
        git_bin = _require_executable("git")
        prek_bin = _resolve_prek()
        repo_root = _repo_root(git_bin, Path.cwd())
        files = _list_candidate_files(git_bin, repo_root)
        staged_blobs = _list_differing_staged_blobs(git_bin, repo_root)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    env = _prek_env(repo_root)
    if files:
        worktree_rc = _run_hooks_over_files(prek_bin, repo_root, env, files)
        if worktree_rc != 0:
            return worktree_rc

    if staged_blobs:
        try:
            return _scan_staged_blobs(git_bin, prek_bin, repo_root, env, staged_blobs)
        except RuntimeError as exc:
            sys.stderr.write(f"{exc}\n")
            return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
