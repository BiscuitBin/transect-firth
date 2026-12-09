# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Shared helpers for running Git in tests isolated from host configuration."""

import os
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING

import anyio

if TYPE_CHECKING:
    from pathlib import Path

_ISOLATED_GIT_ENV: dict[str, str] = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_EDITOR": "false",
    "GIT_SEQUENCE_EDITOR": "false",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


@dataclass(frozen=True)
class ProcessResult:
    """Decoded result of a completed child process."""

    returncode: int
    stdout: str
    stderr: str


def git_bin() -> str:
    """Resolve the `git` executable on PATH.

    Returns:
        Absolute path to `git`.
    """
    git = shutil.which("git")
    assert git is not None, "git executable not found on PATH"
    return git


def isolated_git_env(
    extra: dict[str, str] | None = None,
    *,
    strip_virtual_env: bool = False,
) -> dict[str, str]:
    """Build a child-process environment isolated from ambient Git config and hooks.

    Strips every inherited `GIT_*` variable first so hook-injected repo paths
    and host overrides cannot leak into test repositories, then disables global
    and system Git config, interactive editors, and terminal prompts.

    Returns:
        Environment dictionary safe for temporary Git repositories.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if strip_virtual_env:
        env.pop("VIRTUAL_ENV", None)
    env.update(_ISOLATED_GIT_ENV)
    if extra is not None:
        env.update(extra)
    return env


async def run_git(
    cwd: Path,
    *args: str,
    check_ok: bool = True,
    extra_env: dict[str, str] | None = None,
    strip_virtual_env: bool = False,
) -> ProcessResult:
    """Run Git in `cwd` through anyio with isolated config and non-interactive settings.

    Returns:
        Decoded process exit code, stdout, and stderr.
    """
    proc = await anyio.run_process(
        [git_bin(), *args],
        cwd=cwd,
        env=isolated_git_env(extra_env, strip_virtual_env=strip_virtual_env),
        check=False,
    )
    result = ProcessResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )
    if check_ok:
        assert result.returncode == 0, (
            f"git {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
        )
    return result
