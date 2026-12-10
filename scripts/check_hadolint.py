# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Lint Dockerfiles offline using the SHA-256-verified hadolint binary."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

EMPTY_CONFIG_YAML = "{}\n"
INSTALL_HOOKS_SCRIPT = Path(__file__).resolve().with_name("install_hooks.py")
HADOLINT_CONFIG_NAMES = (".hadolint.yaml", ".hadolint.yml")


def _resolve_verified_hadolint() -> str:
    """Resolve and SHA-256-verify the cached `hadolint` binary via `scripts/install_hooks.py`.

    Returns:
        Absolute path to the verified `hadolint` executable.

    Raises:
        RuntimeError: If the verified `hadolint` binary is missing or fails checksum verification.
    """
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  current python interpreter, fixed script path, no shell
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--verify-hadolint", "--print-path"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        msg = detail or f"hadolint-check: verification failed with exit code {proc.returncode}"
        raise RuntimeError(msg)
    resolved = proc.stdout.strip()
    if not resolved:
        msg = "hadolint-check: verification returned an empty path"
        raise RuntimeError(msg)
    return resolved


def _sanitized_hadolint_env() -> dict[str, str]:
    """Build an environment stripped of `HADOLINT_*` overrides that could weaken lint rules.

    Returns:
        Copy of `os.environ` without any `HADOLINT_*` variables.
    """
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("HADOLINT_")}


def _normalize_cli_path(path_arg: str) -> str:
    """Prefix leading-dash paths with `./` so `hadolint` never parses them as flags.

    Returns:
        Safe path string for `hadolint` CLI arguments.
    """
    return f"./{path_arg}" if path_arg.startswith("-") else path_arg


def _is_tracked_root_file(cwd: Path, filename: str) -> bool:
    """Return whether `filename` is a tracked/staged regular file at the Git worktree root.

    Returns:
        `True` if `cwd` is a Git worktree root and `filename` is in the active index.
    """
    git_bin = shutil.which("git")
    if git_bin is None:
        return False
    top_proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, "rev-parse", "--show-toplevel"],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if top_proc.returncode != 0:
        return False
    if Path(top_proc.stdout.strip()).resolve() != cwd.resolve():
        return False
    ls_proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, "ls-files", "--error-unmatch", "--", filename],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    return ls_proc.returncode == 0


def _find_repo_config(cwd: Path) -> Path | None:
    """Locate a tracked repository-root `.hadolint.yaml` or `.hadolint.yml` if present.

    Untracked worktree files are ignored so an untracked `.hadolint.yaml` cannot weaken
    rules or expose contents on YAML parse errors during `git commit` or `just check`.

    Returns:
        Path to the tracked repository config file, or `None` when absent/untracked.
    """
    for name in HADOLINT_CONFIG_NAMES:
        candidate = cwd / name
        if candidate.is_file() and not candidate.is_symlink() and _is_tracked_root_file(cwd, name):
            return candidate
    return None


def run_hadolint_check(
    files: Sequence[str],
    *,
    cwd: Path,
    hadolint_bin: str | None = None,
) -> int:
    """Run verified `hadolint` on `files` with isolated config and sanitized environment.

    Returns:
        Exit code from `hadolint` (0 when clean or when `files` is empty).
    """
    binary = hadolint_bin or _resolve_verified_hadolint()
    if not files:
        return 0

    env = _sanitized_hadolint_env()
    normalized = [_normalize_cli_path(path) for path in files]
    repo_config = _find_repo_config(cwd)

    if repo_config is not None:
        proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  verified hadolint executable, explicit config and paths, no shell
            [binary, "--no-color", "--config", str(repo_config), *normalized],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        return proc.returncode

    with tempfile.TemporaryDirectory(prefix="transect-firth-hadolint-") as tmp_dir:
        empty_cfg = Path(tmp_dir) / "hadolint.yaml"
        empty_cfg.write_text(EMPTY_CONFIG_YAML, encoding="utf-8")
        proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  verified hadolint executable, isolated empty config and paths, no shell
            [binary, "--no-color", "--config", str(empty_cfg), *normalized],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        return proc.returncode


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Lint Dockerfiles offline using the SHA-256-verified hadolint binary.",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="Optional working directory (defaults to current working directory).",
    )
    parser.add_argument(
        "files",
        nargs="*",
        help="Dockerfile paths to lint.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run verified offline hadolint checks against passed Dockerfile paths.

    Returns:
        Zero on clean lint, or non-zero on lint findings or verification errors.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    cwd = (args.cwd or Path.cwd()).resolve()
    try:
        return run_hadolint_check(args.files, cwd=cwd)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
