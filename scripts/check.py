# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Run gate recipes in order, stopping at the first failure or worktree change."""

import argparse
import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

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


@dataclass(frozen=True)
class WorktreeSnapshot:
    """Content-addressed snapshot of a git worktree, its index, and HEAD."""

    head: tuple[str, str]
    index: tuple[bytes, bytes, tuple[tuple[bytes, bytes], ...], bytes]
    files: dict[str, tuple[str, ...]]


def _extract_index_flags(debug_stdout: bytes) -> tuple[tuple[bytes, bytes], ...]:
    """Extract `(path, flags)` pairs from `git ls-files -z --debug` output.

    Returns:
        Ordered tuple of `(raw_path, raw_flags)` pairs from the git index.

    Raises:
        RuntimeError: If `git ls-files --debug` output is malformed.
    """
    if not debug_stdout:
        return ()
    entries: list[tuple[bytes, bytes]] = []
    pos = 0
    total = len(debug_stdout)
    while pos < total:
        nul = debug_stdout.find(b"\x00", pos)
        if nul == -1:
            msg = "check: unexpected git ls-files --debug output (missing NUL)"
            raise RuntimeError(msg)
        path = debug_stdout[pos:nul]
        flags_marker = debug_stdout.find(b"\tflags: ", nul + 1)
        if flags_marker == -1:
            msg = "check: unexpected git ls-files --debug output (missing flags)"
            raise RuntimeError(msg)
        line_end = debug_stdout.find(b"\n", flags_marker)
        if line_end == -1:
            line_end = total
        flags = debug_stdout[flags_marker + len(b"\tflags: ") : line_end]
        entries.append((path, flags))
        pos = line_end + 1
    return tuple(entries)


def _require_executable(name: str) -> str:
    """Resolve an executable path to an absolute path.

    Returns:
        Absolute path to the requested executable.

    Raises:
        RuntimeError: If the executable cannot be found.
    """
    resolved = shutil.which(name)
    if resolved is None:
        msg = f"check: executable not found: {name}"
        raise RuntimeError(msg)
    return str(Path(resolved).absolute())


def _git_env() -> dict[str, str]:
    """Build an environment stripped of repo- and index-redirecting `GIT_*` overrides.

    Returns:
        Copy of `os.environ` safe for inspecting the current worktree with Git.
    """
    env = os.environ.copy()
    for var in _GIT_REPO_ENV_VARS:
        env.pop(var, None)
    return env


def _step_env(repo_root: Path, just_bin: str) -> dict[str, str]:
    """Build the isolated offline environment for running each `just` check recipe.

    Returns:
        Environment dict pinned to `repo_root/.venv` and `UV_OFFLINE=1`.
    """
    env = _git_env()
    for var in _CONFLICTING_UV_ENV_VARS:
        env.pop(var, None)
    for var in [key for key in env if key.startswith(("PYTEST_", "COVERAGE_"))]:
        env.pop(var, None)
    env["UV_PROJECT_ENVIRONMENT"] = str(repo_root / ".venv")
    env["UV_OFFLINE"] = "1"
    env["JUST_EXECUTABLE"] = just_bin
    return env


def _run_git(git_bin: str, cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run a git command without invoking a shell.

    Returns:
        Completed process capturing raw stdout and stderr bytes.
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
    """Find the top-level directory of the current git worktree.

    Returns:
        Absolute path to the worktree root.

    Raises:
        RuntimeError: If `cwd` is not inside a git worktree.
    """
    result = _run_git(git_bin, cwd, "rev-parse", "--show-toplevel")
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        msg = f"check: not inside a git worktree: {detail}"
        raise RuntimeError(msg)
    return Path(os.fsdecode(result.stdout.rstrip(b"\r\n")))


def _snapshot_head(git_bin: str, repo_root: Path) -> tuple[str, str]:
    """Capture current HEAD commit hash and symbolic ref, handling unborn or detached HEAD.

    Returns:
        Tuple of `(commit_oid_or_unborn, symbolic_ref_or_detached)`.
    """
    commit = _run_git(git_bin, repo_root, "rev-parse", "--verify", "HEAD")
    commit_oid = (
        commit.stdout.decode("utf-8", errors="replace").strip()
        if commit.returncode == 0
        else "<unborn>"
    )
    symref = _run_git(git_bin, repo_root, "symbolic-ref", "-q", "HEAD")
    ref_name = (
        symref.stdout.decode("utf-8", errors="replace").strip()
        if symref.returncode == 0
        else "<detached>"
    )
    return (commit_oid, ref_name)


def _fingerprint_regular_file(path: Path, mode: int) -> tuple[str, ...]:
    """Compute a content hash fingerprint for a regular file.

    Returns:
        Tuple encoding regular-file permissions and SHA-256 digest, or missing/unreadable state.
    """
    try:
        with path.open("rb") as fh:
            digest = hashlib.file_digest(fh, "sha256").hexdigest()
    except FileNotFoundError:
        return ("missing",)
    except OSError as exc:
        return ("unreadable", f"{stat.S_IMODE(mode):o}", type(exc).__name__)
    return ("file", f"{stat.S_IMODE(mode):o}", digest)


def _fingerprint_path(path: Path) -> tuple[str, ...]:
    """Compute a content- and metadata-sensitive fingerprint for one worktree path.

    Returns:
        Tuple encoding entry kind, permissions, and content hash or symlink target.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError, NotADirectoryError:
        return ("missing",)
    except OSError as exc:
        return ("unreadable", type(exc).__name__)

    mode = st.st_mode
    result: tuple[str, ...]
    if stat.S_ISLNK(mode):
        try:
            result = ("symlink", str(path.readlink()))
        except OSError as exc:
            result = ("unreadable-symlink", type(exc).__name__)
    elif stat.S_ISDIR(mode):
        result = ("dir", f"{stat.S_IMODE(mode):o}")
    elif stat.S_ISREG(mode):
        result = _fingerprint_regular_file(path, mode)
    else:
        result = ("other", f"{mode:o}")
    return result


def _record_entry(
    repo_root: Path,
    rel: str,
    files: dict[str, tuple[str, ...]],
) -> None:
    """Fingerprint `rel` and recursively descend into nested directory entries."""
    normalized = rel.rstrip("/")
    full = repo_root / normalized
    fingerprint = _fingerprint_path(full)
    files[normalized] = fingerprint
    if fingerprint[0] != "dir":
        return

    for dirpath, dirnames, filenames in os.walk(full, followlinks=False):
        dirnames.sort()
        filenames.sort()
        current = Path(dirpath)
        for child_name in [*dirnames, *filenames]:
            child = current / child_name
            child_rel = child.relative_to(repo_root).as_posix()
            files[child_rel] = _fingerprint_path(child)


def _snapshot_worktree(git_bin: str, repo_root: Path) -> WorktreeSnapshot:
    """Snapshot HEAD, the git index (including flags), and tracked/non-repo-ignored files.

    Returns:
        Immutable snapshot of HEAD, index entries/flags, and fingerprinted paths.

    Raises:
        RuntimeError: If any git inspection command fails.
    """
    head = _snapshot_head(git_bin, repo_root)

    index_proc = _run_git(git_bin, repo_root, "ls-files", "-z", "--stage")
    if index_proc.returncode != 0:
        detail = index_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"check: failed to read git index: {detail}"
        raise RuntimeError(msg)

    verbose_proc = _run_git(git_bin, repo_root, "ls-files", "-z", "-v")
    if verbose_proc.returncode != 0:
        detail = verbose_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"check: failed to read git index status flags: {detail}"
        raise RuntimeError(msg)

    debug_proc = _run_git(git_bin, repo_root, "ls-files", "-z", "--debug")
    if debug_proc.returncode != 0:
        detail = debug_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"check: failed to read git index debug flags: {detail}"
        raise RuntimeError(msg)

    resolve_undo_proc = _run_git(git_bin, repo_root, "ls-files", "-z", "--resolve-undo")
    if resolve_undo_proc.returncode != 0:
        detail = resolve_undo_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"check: failed to read git index resolve-undo records: {detail}"
        raise RuntimeError(msg)

    # Honour only the repository's root .gitignore, never nested .gitignore files a step
    # could create, core.excludesFile, or .git/info/exclude.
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
    files_proc = _run_git(git_bin, repo_root, *ls_args)
    if files_proc.returncode != 0:
        detail = files_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"check: failed to list worktree files: {detail}"
        raise RuntimeError(msg)

    rel_paths = sorted({os.fsdecode(entry) for entry in files_proc.stdout.split(b"\x00") if entry})
    files: dict[str, tuple[str, ...]] = {}
    for rel in rel_paths:
        _record_entry(repo_root, rel, files)
    index = (
        index_proc.stdout,
        verbose_proc.stdout,
        _extract_index_flags(debug_proc.stdout),
        resolve_undo_proc.stdout,
    )
    return WorktreeSnapshot(head=head, index=index, files=files)


def _diff_snapshots(before: WorktreeSnapshot, after: WorktreeSnapshot) -> list[str]:
    """Describe any differences between two worktree snapshots.

    Returns:
        Human-readable list of detected changes; empty when snapshots match.
    """
    changes: list[str] = []
    if before.head != after.head:
        changes.append(f"HEAD changed: {before.head!r} -> {after.head!r}")
    if before.index != after.index:
        changes.append("git index changed")

    before_paths = set(before.files)
    after_paths = set(after.files)

    changes.extend(f"added: {path}" for path in sorted(after_paths - before_paths))
    changes.extend(f"removed: {path}" for path in sorted(before_paths - after_paths))
    changes.extend(
        f"modified: {path}"
        for path in sorted(before_paths & after_paths)
        if before.files[path] != after.files[path]
    )
    return changes


_UV_VERSION_MIN_FIELDS = 2


def _verify_uv_version(repo_root: Path) -> None:
    """Verify the resolved `uv` binary matches `[tool.uv] required-version` when pinned.

    Raises:
        RuntimeError: If `pyproject.toml` pins an exact `uv` version and `uv --version` differs.
    """
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        msg = f"check: failed to read {pyproject_path}: {exc}"
        raise RuntimeError(msg) from exc

    tool = data.get("tool")
    uv_cfg = tool.get("uv") if isinstance(tool, dict) else None
    required = uv_cfg.get("required-version") if isinstance(uv_cfg, dict) else None
    if not isinstance(required, str) or not required.startswith("=="):
        return

    expected = required.removeprefix("==").strip()
    uv_bin = _require_executable("uv")
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved uv executable, fixed --version arg, no shell
        [uv_bin, "--version"],
        cwd=repo_root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"check: failed to run uv --version: {detail}"
        raise RuntimeError(msg)

    version_line = proc.stdout.decode("utf-8", errors="replace").strip()
    parts = version_line.split()
    actual = parts[1] if len(parts) >= _UV_VERSION_MIN_FIELDS else ""
    if actual != expected:
        msg = (
            f"check: expected uv {expected} (from {pyproject_path}), "
            f"found {actual or 'unknown'} ({version_line})"
        )
        raise RuntimeError(msg)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run just gate recipes offline and fail if any step fails or mutates git.",
    )
    parser.add_argument(
        "--just",
        default="just",
        help="Path to the just executable to invoke for each step.",
    )
    parser.add_argument(
        "steps",
        nargs="+",
        help="Just recipes to execute in order.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run each requested just recipe offline and verify the worktree stays unchanged.

    Returns:
        Zero if every step passes cleanly, or a non-zero exit status on failure.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    try:
        git_bin = _require_executable("git")
        just_bin = _require_executable(args.just)
        repo_root = _repo_root(git_bin, Path.cwd())
        _verify_uv_version(repo_root)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    sys.stdout.write(f"Python {platform.python_version()}\n")
    sys.stdout.flush()

    env = _step_env(repo_root, just_bin)

    try:
        baseline = _snapshot_worktree(git_bin, repo_root)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    for step in args.steps:
        sys.stdout.write(f"==> just {step}\n")
        sys.stdout.flush()

        proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved just executable, recipe arg, no shell
            [just_bin, step],
            cwd=repo_root,
            env=env,
            check=False,
        )
        try:
            after = _snapshot_worktree(git_bin, repo_root)
        except RuntimeError as exc:
            sys.stderr.write(f"{exc}\n")
            return 2
        changes = _diff_snapshots(baseline, after)

        if proc.returncode != 0:
            sys.stderr.write(f"check: step '{step}' failed with exit code {proc.returncode}\n")
            if changes:
                sys.stderr.write(f"check: step '{step}' also changed the worktree:\n")
                for line in changes:
                    sys.stderr.write(f"  {line}\n")
            return proc.returncode

        if changes:
            sys.stderr.write(f"check: step '{step}' changed the worktree:\n")
            for line in changes:
                sys.stderr.write(f"  {line}\n")
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
