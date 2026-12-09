# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Scan tracked, staged, and non-ignored untracked files for secrets before other checks run."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

BATCH_SIZE = 200
SECRET_HOOK_IDS = ("gitleaks", "detect-private-key")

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

_CONFLICTING_UV_ENV_VARS: tuple[str, ...] = (
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "PYTHONSTARTUP",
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
        Environment dict pinned to `repo_root/.venv` and `UV_OFFLINE=1`.
    """
    env = _git_env()
    for var in _CONFLICTING_UV_ENV_VARS:
        env.pop(var, None)
    env["UV_PROJECT_ENVIRONMENT"] = str(repo_root / ".venv")
    env["UV_OFFLINE"] = "1"
    return env


def _repo_root(git_bin: str, cwd: Path) -> Path:
    """Return the top-level directory of the current git worktree.

    Returns:
        Absolute path to the worktree root.

    Raises:
        RuntimeError: If `cwd` is not inside a git worktree.
    """
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, "rev-parse", "--show-toplevel"],
        cwd=cwd,
        env=_git_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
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
        git_bin,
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

    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        ls_args,
        cwd=repo_root,
        env=_git_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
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


def main() -> int:
    """Run redacted `gitleaks` and `detect-private-key` hooks over all non-ignored repo files.

    Returns:
        Zero if no secrets are found, or a non-zero exit code on detection or setup error.
    """
    try:
        git_bin = _require_executable("git")
        prek_bin = _resolve_prek()
        repo_root = _repo_root(git_bin, Path.cwd())
        files = _list_candidate_files(git_bin, repo_root)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    if not files:
        return 0

    env = _prek_env(repo_root)
    for hook_id in SECRET_HOOK_IDS:
        for start in range(0, len(files), BATCH_SIZE):
            batch = [
                f"./{p}" if p.startswith("-") else p for p in files[start : start + BATCH_SIZE]
            ]
            proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved prek executable, file batch args, no shell
                [prek_bin, "run", hook_id, "--files", *batch],
                cwd=repo_root,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            if proc.returncode != 0:
                return proc.returncode

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
