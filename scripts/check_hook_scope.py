# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Run commit-time Python lint/typecheck hooks scoped to scanned staged or tracked files."""

import argparse
import configparser
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SCOPE_ENV_VAR = "TRANSECT_FIRTH_HOOK_SCOPE"
BATCH_SIZE = 200
SECRET_HOOK_IDS = ("gitleaks", "detect-private-key")
RUFF_CONFIG_PATHS = frozenset({"ruff.toml", "scripts/ruff.toml"})
MYPY_CONFIG_PATHS = frozenset({"mypy.ini"})
DEFAULT_MYPY_ROOTS = ("src", "tests", "scripts")


def _resolve_tool(name: str) -> str:
    """Resolve a tool from the active Python environment before falling back to PATH.

    Returns:
        Absolute path to the requested executable.

    Raises:
        RuntimeError: If the executable cannot be found.
    """
    sibling = Path(sys.executable).parent / name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    resolved = shutil.which(name)
    if resolved is None:
        msg = f"hook-scope: executable not found: {name}"
        raise RuntimeError(msg)
    return str(Path(resolved).absolute())


def _run_git(git_bin: str, cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run a git command preserving hook `GIT_INDEX_FILE` / `GIT_DIR` context.

    Returns:
        Completed process capturing raw bytes.
    """
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )


def _repo_root(git_bin: str, cwd: Path) -> Path:
    """Resolve the current worktree root directory.

    Returns:
        Absolute path to the worktree root.

    Raises:
        RuntimeError: If `cwd` is not inside a git worktree.
    """
    proc = _run_git(git_bin, cwd, "rev-parse", "--show-toplevel")
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"hook-scope: not inside a git worktree: {detail}"
        raise RuntimeError(msg)
    return Path(os.fsdecode(proc.stdout.rstrip(b"\r\n")))


def _list_staged_paths(git_bin: str, repo_root: Path) -> list[str]:
    """Return existing regular file paths staged for the active commit.

    Returns:
        Sorted list of repo-relative staged paths.

    Raises:
        RuntimeError: If `git diff --cached` fails.
    """
    proc = _run_git(
        git_bin,
        repo_root,
        "diff",
        "--cached",
        "--name-only",
        "--diff-filter=ACMR",
        "-z",
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"hook-scope: failed to list staged files: {detail}"
        raise RuntimeError(msg)
    paths = sorted({os.fsdecode(entry) for entry in proc.stdout.split(b"\x00") if entry})
    return [
        path
        for path in paths
        if not (repo_root / path).is_symlink() and (repo_root / path).is_file()
    ]


def _list_tracked_paths(git_bin: str, repo_root: Path) -> list[str]:
    """Return existing tracked regular file paths from the Git index.

    Returns:
        Sorted list of repo-relative tracked paths.

    Raises:
        RuntimeError: If `git ls-files --cached` fails.
    """
    proc = _run_git(git_bin, repo_root, "ls-files", "-z", "--cached")
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"hook-scope: failed to list tracked files: {detail}"
        raise RuntimeError(msg)
    paths = sorted({os.fsdecode(entry) for entry in proc.stdout.split(b"\x00") if entry})
    return [
        path
        for path in paths
        if not (repo_root / path).is_symlink() and (repo_root / path).is_file()
    ]


def _is_python_file(rel_path: str) -> bool:
    """Check whether `rel_path` has a Python source or stub suffix.

    Returns:
        `True` for `.py` or `.pyi` files, else `False`.
    """
    return rel_path.endswith((".py", ".pyi"))


def _normalize_cli_path(rel_path: str) -> str:
    """Prefix leading-dash paths with `./` so downstream CLIs never parse them as flags.

    Returns:
        Safe relative path string.
    """
    return f"./{rel_path}" if rel_path.startswith("-") else rel_path


def _prescan_secrets(repo_root: Path, files: list[str]) -> None:
    """Run redacted `gitleaks` and `detect-private-key` over `files` using root single-config mode.

    Raises:
        RuntimeError: If secret scanning detects a leak or fails.
    """
    if not files:
        return
    config_path = repo_root / ".pre-commit-config.yaml"
    if not config_path.is_file():
        msg = "hook-scope: missing .pre-commit-config.yaml for secret pre-scan"
        raise RuntimeError(msg)
    prek_bin = _resolve_tool("prek")
    env = os.environ.copy()
    env.pop("GITLEAKS_CONFIG", None)
    env.pop("GITLEAKS_CONFIG_TOML", None)
    env.pop(SCOPE_ENV_VAR, None)
    env["UV_OFFLINE"] = "1"

    for hook_id in SECRET_HOOK_IDS:
        for start in range(0, len(files), BATCH_SIZE):
            batch = [_normalize_cli_path(path) for path in files[start : start + BATCH_SIZE]]
            proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved prek executable, explicit config and file batch, no shell
                [prek_bin, "run", "--config", str(config_path), hook_id, "--files", *batch],
                cwd=repo_root,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            if proc.returncode != 0:
                msg = (
                    f"hook-scope: secret pre-scan ({hook_id}) "
                    f"failed with exit code {proc.returncode}"
                )
                raise RuntimeError(msg)


def _read_mypy_scope(repo_root: Path) -> tuple[tuple[str, ...], re.Pattern[str] | None]:
    """Read configured roots (`files`) and optional `exclude` regex from `mypy.ini`.

    Returns:
        Tuple of `(root_prefixes, compiled_exclude_or_none)`.
    """
    ini_path = repo_root / "mypy.ini"
    if not ini_path.is_file():
        return (DEFAULT_MYPY_ROOTS, None)
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(ini_path, encoding="utf-8")
    if not parser.has_section("mypy"):
        return (DEFAULT_MYPY_ROOTS, None)
    raw_files = parser.get("mypy", "files", fallback="")
    roots = (
        tuple(part.strip().rstrip("/") for part in raw_files.split(",") if part.strip())
        or DEFAULT_MYPY_ROOTS
    )
    raw_exclude = parser.get("mypy", "exclude", fallback="").strip()
    if not raw_exclude:
        return (roots, None)
    if (
        len(raw_exclude) >= 2  # ruff: ignore[magic-value-comparison]  quoted string bounds
        and raw_exclude[0] == raw_exclude[-1]
        and raw_exclude[0] in {"'", '"'}
    ):
        raw_exclude = raw_exclude[1:-1]
    return (roots, re.compile(raw_exclude))


def _matches_mypy_scope(
    rel_path: str,
    roots: tuple[str, ...],
    exclude_re: re.Pattern[str] | None,
) -> bool:
    """Return whether `rel_path` falls under `mypy.ini`'s configured roots and exclude pattern.

    Returns:
        `True` if mypy should check `rel_path`, else `False`.
    """
    if not _is_python_file(rel_path):
        return False
    in_root = any(rel_path == root or rel_path.startswith(f"{root}/") for root in roots)
    if not in_root:
        return False
    return exclude_re is None or exclude_re.search(rel_path) is None


def _run_checked_tool(cmd: list[str], cwd: Path, label: str) -> None:
    """Execute a linter/typechecker command and raise on non-zero exit.

    Raises:
        RuntimeError: If the command exits non-zero.
    """
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved tool executable, explicit args, no shell
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    if proc.returncode != 0:
        msg = f"hook-scope: {label} failed with exit code {proc.returncode}"
        raise RuntimeError(msg)


def _run_py_lint(repo_root: Path, git_bin: str, scope: str) -> None:
    """Run ruff lint and format checks for the requested hook scope."""
    if scope == "staged":
        staged = _list_staged_paths(git_bin, repo_root)
        if any(path in RUFF_CONFIG_PATHS for path in staged):
            targets = [
                path for path in _list_tracked_paths(git_bin, repo_root) if _is_python_file(path)
            ]
            _prescan_secrets(repo_root, targets)
        else:
            targets = [path for path in staged if _is_python_file(path)]
    elif scope == "tracked":
        targets = [
            path for path in _list_tracked_paths(git_bin, repo_root) if _is_python_file(path)
        ]
    else:
        # Direct `prek run` / `just py-lint-hook` without a caller scope stays strictly on
        # tracked files (never untracked drafts) and pre-scans secrets before invoking ruff.
        targets = [
            path for path in _list_tracked_paths(git_bin, repo_root) if _is_python_file(path)
        ]
        _prescan_secrets(repo_root, targets)

    if not targets:
        return
    ruff_bin = _resolve_tool("ruff")
    cli_targets = [_normalize_cli_path(path) for path in targets]
    _run_checked_tool(
        [ruff_bin, "check", "--force-exclude", "--", *cli_targets], repo_root, "ruff check"
    )
    _run_checked_tool(
        [ruff_bin, "format", "--check", "--force-exclude", "--", *cli_targets],
        repo_root,
        "ruff format --check",
    )


def _list_importable_python_paths(git_bin: str, repo_root: Path) -> list[str]:
    """Return tracked and non-ignored untracked regular Python files mypy may import.

    Honours only the repository's root `.gitignore` so nested `.gitignore` files or global
    excludes cannot hide secrets from the redacted pre-scan before `mypy` follows imports.

    Returns:
        Sorted list of repo-relative `.py`/`.pyi` paths.

    Raises:
        RuntimeError: If `git ls-files` fails.
    """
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
    proc = _run_git(git_bin, repo_root, *ls_args)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"hook-scope: failed to list importable Python files: {detail}"
        raise RuntimeError(msg)
    paths = sorted({os.fsdecode(entry) for entry in proc.stdout.split(b"\x00") if entry})
    return [
        path
        for path in paths
        if _is_python_file(path)
        and not (repo_root / path).is_symlink()
        and (repo_root / path).is_file()
    ]


def _run_py_typecheck(repo_root: Path, git_bin: str, scope: str) -> None:
    """Run mypy strict checks for the requested hook scope."""
    roots, exclude_re = _read_mypy_scope(repo_root)
    if scope == "staged":
        staged = _list_staged_paths(git_bin, repo_root)
        if any(path in MYPY_CONFIG_PATHS for path in staged):
            targets = [
                path
                for path in _list_tracked_paths(git_bin, repo_root)
                if _matches_mypy_scope(path, roots, exclude_re)
            ]
        else:
            targets = [path for path in staged if _matches_mypy_scope(path, roots, exclude_re)]
    else:
        targets = [
            path
            for path in _list_tracked_paths(git_bin, repo_root)
            if _matches_mypy_scope(path, roots, exclude_re)
        ]

    if not targets:
        return

    # mypy follows imports into live-checkout modules (including untracked drafts), where a
    # malformed `# type:` comment can echo raw source text. Run a redacted pre-scan over all
    # importable Python files (or any untracked non-ignored ones in `just lint`, where tracked
    # files were already scanned) before invoking mypy.
    importable = _list_importable_python_paths(git_bin, repo_root)
    if scope == "tracked":
        tracked_set = set(_list_tracked_paths(git_bin, repo_root))
        prescan_targets = [path for path in importable if path not in tracked_set]
    else:
        prescan_targets = importable
    _prescan_secrets(repo_root, prescan_targets)

    mypy_bin = _resolve_tool("mypy")
    cli_targets = [_normalize_cli_path(path) for path in targets]
    _run_checked_tool([mypy_bin, "--", *cli_targets], repo_root, "mypy")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run scoped Python lint or typecheck hooks without reading untracked drafts.",
    )
    parser.add_argument(
        "gate",
        choices=("py-lint", "py-typecheck"),
        help="Hook gate to execute.",
    )
    return parser.parse_args(argv)


def _run_gate(gate: str, scope: str) -> None:
    """Resolve repo context and dispatch the requested hook gate."""
    git_bin = _resolve_tool("git")
    repo_root = _repo_root(git_bin, Path.cwd())
    if gate == "py-lint":
        _run_py_lint(repo_root, git_bin, scope)
    else:
        _run_py_typecheck(repo_root, git_bin, scope)


def main(argv: list[str] | None = None) -> int:
    """Execute the requested hook gate for the active commit or lint scope.

    Returns:
        Zero on success, or 1 if the gate fails.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    scope = os.environ.get(SCOPE_ENV_VAR, "").strip()
    try:
        _run_gate(args.gate, scope)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
