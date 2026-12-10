# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Tests for scripts/check.py step orchestration and worktree mutation detection."""

import itertools
import os
import shlex
import shutil
import stat
import sys
import tomllib
from pathlib import Path

import anyio
import pytest

from git_helpers import ProcessResult, git_bin, isolated_git_env, run_git

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check.py"
STEP_FAILURE_EXIT_CODE = 7
_LAUNCHER_IDS = itertools.count(1)


def _just_bin() -> str:
    """Resolve `just` from `JUST_EXECUTABLE`, PATH, or `~/.local/bin`.

    Returns:
        Absolute path to `just`.
    """
    explicit = os.environ.get("JUST_EXECUTABLE")
    if explicit:
        resolved_explicit = shutil.which(explicit)
        if resolved_explicit is not None:
            return resolved_explicit
    search_path = os.pathsep.join(
        part for part in (os.environ.get("PATH", ""), str(Path.home() / ".local" / "bin")) if part
    )
    resolved = shutil.which("just", path=search_path)
    assert resolved is not None, "just executable not found on PATH or in ~/.local/bin"
    return resolved


async def _init_repo(repo: Path) -> Path:
    """Create a minimal git repository with one commit and a .gitignore.

    Returns:
        Path to the initialized repository root.
    """
    await anyio.Path(repo).mkdir(parents=True, exist_ok=True)
    await run_git(repo, "init")
    (repo / ".gitignore").write_text(".cache/\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("alpha\n", encoding="utf-8")
    (repo / "link.txt").symlink_to("tracked.txt")
    await run_git(repo, "add", ".gitignore", "tracked.txt", "link.txt")
    await run_git(repo, "commit", "-m", "initial")
    return repo


def _make_fake_just(directory: Path, body: str) -> Path:
    """Write an executable launcher invoking Python with quoted paths for `just <step>`.

    Returns:
        Path to the executable launcher script.
    """
    directory.mkdir(parents=True, exist_ok=True)
    idx = next(_LAUNCHER_IDS)
    py_script = directory / f"fake-just-{idx}.py"
    py_script.write_text(body, encoding="utf-8")
    launcher = directory / f"fake-just-{idx}"
    launcher.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(py_script))} "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    return launcher


def _make_shell_just(directory: Path, body: str) -> Path:
    """Write an executable POSIX sh launcher for `just <step>`.

    Returns:
        Path to the executable launcher script.
    """
    directory.mkdir(parents=True, exist_ok=True)
    idx = next(_LAUNCHER_IDS)
    launcher = directory / f"fake-just-{idx}"
    launcher.write_text(f"#!/bin/sh\nset -eu\n{body}\n", encoding="utf-8")
    launcher.chmod(0o755)
    return launcher


async def _run_check(
    repo: Path,
    fake_just: Path,
    *steps: str,
    extra_env: dict[str, str] | None = None,
) -> ProcessResult:
    proc = await anyio.run_process(
        [sys.executable, str(CHECK_SCRIPT), "--just", str(fake_just), *steps],
        cwd=repo,
        env=isolated_git_env(extra_env),
        check=False,
    )
    return ProcessResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


async def test_runs_steps_in_order_with_uv_offline(tmp_path: Path) -> None:
    """All steps run in order with UV_OFFLINE=1 and no inherited VIRTUAL_ENV."""
    repo = await _init_repo(tmp_path / "repo")
    log_file = tmp_path / "steps.log"
    fake_just = _make_fake_just(
        tmp_path,
        f"""
import os, sys
from pathlib import Path
with Path({str(log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"{{sys.argv[1]}}:{{os.environ.get('UV_OFFLINE')}}:{{os.environ.get('VIRTUAL_ENV')}}\\n")
""",
    )

    result = await _run_check(
        repo,
        fake_just,
        "step-one",
        "step-two",
        extra_env={"VIRTUAL_ENV": str(tmp_path / "other-venv")},
    )

    assert result.returncode == 0, result.stderr
    assert log_file.read_text(encoding="utf-8").splitlines() == [
        "step-one:1:None",
        "step-two:1:None",
    ]


async def test_stops_at_first_failing_step(tmp_path: Path) -> None:
    """A non-zero step halts immediately and later steps do not run."""
    repo = await _init_repo(tmp_path / "repo")
    log_file = tmp_path / "steps.log"
    fake_just = _make_fake_just(
        tmp_path,
        f"""
import sys
from pathlib import Path
step = sys.argv[1]
with Path({str(log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(step + "\\n")
if step == "bad":
    sys.exit({STEP_FAILURE_EXIT_CODE})
""",
    )

    result = await _run_check(repo, fake_just, "ok", "bad", "never")

    assert result.returncode == STEP_FAILURE_EXIT_CODE
    assert log_file.read_text(encoding="utf-8").splitlines() == ["ok", "bad"]


async def test_passes_with_preexisting_uncommitted_and_untracked_changes(tmp_path: Path) -> None:
    """Pre-existing staged, unstaged, and untracked changes are allowed if untouched."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / "tracked.txt").write_text("staged-content\n", encoding="utf-8")
    await run_git(repo, "add", "tracked.txt")
    (repo / "tracked.txt").write_text("unstaged-content\n", encoding="utf-8")
    (repo / "notes.txt").write_text("untracked\n", encoding="utf-8")
    fake_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")

    result = await _run_check(repo, fake_just, "noop")

    assert result.returncode == 0, result.stderr


async def test_ignores_gitignored_files_written_by_step(tmp_path: Path) -> None:
    """Writing into gitignored cache directories does not fail the worktree check."""
    repo = await _init_repo(tmp_path / "repo")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
cache = Path(".cache")
cache.mkdir(exist_ok=True)
(cache / "tool.dat").write_text("cached\\n", encoding="utf-8")
""",
    )

    result = await _run_check(repo, fake_just, "cache-writer")

    assert result.returncode == 0, result.stderr


async def test_fails_when_step_creates_untracked_file_and_stops(tmp_path: Path) -> None:
    """A new non-ignored file fails the step and prevents subsequent steps from running."""
    repo = await _init_repo(tmp_path / "repo")
    log_file = tmp_path / "steps.log"
    fake_just = _make_fake_just(
        tmp_path,
        f"""
import sys
from pathlib import Path
step = sys.argv[1]
with Path({str(log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(step + "\\n")
if step == "dirty":
    Path("leftover.txt").write_text("oops\\n", encoding="utf-8")
""",
    )

    result = await _run_check(repo, fake_just, "dirty", "never")

    assert result.returncode != 0
    assert "leftover.txt" in result.stderr
    assert log_file.read_text(encoding="utf-8").splitlines() == ["dirty"]


async def test_fails_when_step_modifies_already_modified_tracked_file(tmp_path: Path) -> None:
    """Content changes to an already-modified tracked file are detected."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / "tracked.txt").write_text("dirty-1\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").write_text("dirty-2\\n", encoding="utf-8")
""",
    )

    result = await _run_check(repo, fake_just, "mutate-dirty-tracked")

    assert result.returncode != 0
    assert "tracked.txt" in result.stderr


async def test_fails_when_step_modifies_already_untracked_file(tmp_path: Path) -> None:
    """Content changes to an already-untracked file are detected."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / "scratch.txt").write_text("draft-1\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("scratch.txt").write_text("draft-2\\n", encoding="utf-8")
""",
    )

    result = await _run_check(repo, fake_just, "mutate-untracked")

    assert result.returncode != 0
    assert "scratch.txt" in result.stderr


async def test_fails_when_step_deletes_tracked_file(tmp_path: Path) -> None:
    """Deleting a tracked file during a step is detected."""
    repo = await _init_repo(tmp_path / "repo")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").unlink()
""",
    )

    result = await _run_check(repo, fake_just, "delete-tracked")

    assert result.returncode != 0
    assert "tracked.txt" in result.stderr


async def test_fails_when_step_deletes_untracked_file(tmp_path: Path) -> None:
    """Deleting an already-untracked file during a step is detected."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / "scratch.txt").write_text("keep-me\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("scratch.txt").unlink()
""",
    )

    result = await _run_check(repo, fake_just, "delete-untracked")

    assert result.returncode != 0
    assert "scratch.txt" in result.stderr


async def test_fails_when_step_changes_file_mode(tmp_path: Path) -> None:
    """Changing file permission bits during a step is detected."""
    repo = await _init_repo(tmp_path / "repo")
    initial_mode = stat.S_IMODE((repo / "tracked.txt").stat().st_mode)
    new_mode = initial_mode | stat.S_IXUSR
    fake_just = _make_fake_just(
        tmp_path,
        f"""
from pathlib import Path
Path("tracked.txt").chmod({new_mode:#o})
""",
    )

    result = await _run_check(repo, fake_just, "chmod-tracked")

    assert result.returncode != 0
    assert "tracked.txt" in result.stderr


async def test_fails_when_step_mutates_symlink_target(tmp_path: Path) -> None:
    """Changing a symlink target during a step is detected."""
    repo = await _init_repo(tmp_path / "repo")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
link = Path("link.txt")
link.unlink()
link.symlink_to(".gitignore")
""",
    )

    result = await _run_check(repo, fake_just, "repoint-link")

    assert result.returncode != 0
    assert "link.txt" in result.stderr


async def test_fails_when_step_stages_existing_modification(tmp_path: Path) -> None:
    """Mutating the Git index without changing worktree bytes is detected."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / "tracked.txt").write_text("edited\n", encoding="utf-8")
    fake_just = _make_shell_just(tmp_path, f"{shlex.quote(git_bin())} add tracked.txt")

    result = await _run_check(repo, fake_just, "stage-change")

    assert result.returncode != 0
    assert "index" in result.stderr.lower()


async def test_fails_when_step_moves_head(tmp_path: Path) -> None:
    """Advancing HEAD during a step is detected."""
    repo = await _init_repo(tmp_path / "repo")
    fake_just = _make_shell_just(
        tmp_path,
        f"{shlex.quote(git_bin())} commit --allow-empty -m sneaky",
    )

    result = await _run_check(repo, fake_just, "advance-head")

    assert result.returncode != 0
    assert "HEAD" in result.stderr


async def test_works_in_secondary_git_worktree(tmp_path: Path) -> None:
    """Snapshot checks operate cleanly inside a secondary git worktree."""
    primary = await _init_repo(tmp_path / "primary")
    secondary = tmp_path / "secondary"
    await run_git(primary, "worktree", "add", "-b", "wt-branch", str(secondary))

    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    ok_result = await _run_check(secondary, noop_just, "noop")
    assert ok_result.returncode == 0, ok_result.stderr

    dirty_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").write_text("changed-in-wt\\n", encoding="utf-8")
""",
    )
    bad_result = await _run_check(secondary, dirty_just, "dirty")
    assert bad_result.returncode != 0
    assert "tracked.txt" in bad_result.stderr


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
async def test_fails_when_step_flips_index_flag(tmp_path: Path, flag: str) -> None:
    """Flipping assume-unchanged or skip-worktree index flags during a step fails."""
    repo = await _init_repo(tmp_path / "repo")
    fake_just = _make_shell_just(
        tmp_path,
        f"{shlex.quote(git_bin())} update-index {shlex.quote(flag)} tracked.txt",
    )

    result = await _run_check(repo, fake_just, f"flip-{flag.lstrip('-')}")

    assert result.returncode != 0
    assert "index" in result.stderr.lower()


async def test_fails_when_step_writes_file_excluded_only_by_git_info_exclude(
    tmp_path: Path,
) -> None:
    """Files matched only by `.git/info/exclude` are not treated as repo-ignored."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / ".git" / "info" / "exclude").write_text("*.localonly\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("leak.localonly").write_text("leaked\\n", encoding="utf-8")
""",
    )

    result = await _run_check(repo, fake_just, "local-exclude-leak")

    assert result.returncode != 0
    assert "leak.localonly" in result.stderr


async def test_fails_when_step_writes_file_excluded_only_by_global_excludes(
    tmp_path: Path,
) -> None:
    """Files matched only by `core.excludesFile` are not treated as repo-ignored."""
    repo = await _init_repo(tmp_path / "repo")
    global_excludes = tmp_path / "global_excludes"
    global_excludes.write_text("*.globalonly\n", encoding="utf-8")
    global_gitconfig = tmp_path / "global_gitconfig"
    global_gitconfig.write_text(
        f"[core]\n\texcludesFile = {global_excludes}\n",
        encoding="utf-8",
    )
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("leak.globalonly").write_text("leaked\\n", encoding="utf-8")
""",
    )

    result = await _run_check(
        repo,
        fake_just,
        "global-exclude-leak",
        extra_env={"GIT_CONFIG_GLOBAL": str(global_gitconfig)},
    )

    assert result.returncode != 0
    assert "leak.globalonly" in result.stderr


async def test_works_when_repo_and_launcher_paths_contain_spaces(tmp_path: Path) -> None:
    """Check runner and fake-just launcher work when paths contain spaces."""
    repo = await _init_repo(tmp_path / "repo with spaces")
    launcher_dir = tmp_path / "tools with spaces"
    noop_just = _make_fake_just(launcher_dir, "import sys; sys.exit(0)\n")
    ok_result = await _run_check(repo, noop_just, "noop")
    assert ok_result.returncode == 0, ok_result.stderr

    dirty_just = _make_fake_just(
        launcher_dir,
        """
from pathlib import Path
Path("tracked.txt").write_text("space-edit\\n", encoding="utf-8")
""",
    )
    bad_result = await _run_check(repo, dirty_just, "dirty")
    assert bad_result.returncode != 0
    assert "tracked.txt" in bad_result.stderr


async def test_overrides_inherited_uv_project_environment(tmp_path: Path) -> None:
    """Both `scripts/check.py` and `Justfile` pin `UV_PROJECT_ENVIRONMENT` to worktree `.venv`."""
    repo = await _init_repo(tmp_path / "repo with spaces")
    env_log = tmp_path / "env.log"
    fake_just = _make_fake_just(
        tmp_path,
        f"""
import os
from pathlib import Path
Path({str(env_log)!r}).write_text(
    f"{{os.environ.get('UV_PROJECT_ENVIRONMENT')}}|{{os.environ.get('VIRTUAL_ENV')}}",
    encoding="utf-8",
)
""",
    )
    override_venv = str((tmp_path / "inherited-override-venv").resolve())
    override_active = str((tmp_path / "inherited-active-venv").resolve())

    result = await _run_check(
        repo,
        fake_just,
        "check-env",
        extra_env={
            "UV_PROJECT_ENVIRONMENT": override_venv,
            "VIRTUAL_ENV": override_active,
        },
    )
    assert result.returncode == 0, result.stderr
    assert env_log.read_text(encoding="utf-8") == f"{repo.resolve() / '.venv'}|None"

    just_env = os.environ.copy()
    just_env["UV_PROJECT_ENVIRONMENT"] = override_venv
    just_env["VIRTUAL_ENV"] = override_active
    just_eval = await anyio.run_process(
        [_just_bin(), "--evaluate", "UV_PROJECT_ENVIRONMENT"],
        cwd=REPO_ROOT,
        env=just_env,
        check=False,
    )
    assert just_eval.returncode == 0, just_eval.stderr.decode("utf-8", errors="replace")
    evaluated_venv = await anyio.Path(just_eval.stdout.decode("utf-8").strip()).resolve()
    expected_venv = await anyio.Path(REPO_ROOT / ".venv").resolve()
    assert evaluated_venv == expected_venv

    just_py = await anyio.run_process(
        [_just_bin(), "py-test", "--version"],
        cwd=REPO_ROOT,
        env=just_env,
        check=False,
    )
    assert just_py.returncode == 0, just_py.stderr.decode("utf-8", errors="replace")
    assert not await anyio.Path(override_venv).exists()


async def test_ignores_inherited_git_repo_env_vars(tmp_path: Path) -> None:
    """Inherited `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE` cannot redirect snapshots."""
    repo = await _init_repo(tmp_path / "repo")
    other = await _init_repo(tmp_path / "other")
    poison_git_env = {
        "GIT_DIR": str(other / ".git"),
        "GIT_WORK_TREE": str(other),
        "GIT_INDEX_FILE": str(other / ".git" / "index"),
    }

    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    ok_result = await _run_check(repo, noop_just, "noop", extra_env=poison_git_env)
    assert ok_result.returncode == 0, ok_result.stderr

    dirty_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").write_text("mutated-under-poison-git\\n", encoding="utf-8")
""",
    )
    bad_result = await _run_check(repo, dirty_just, "dirty", extra_env=poison_git_env)
    assert bad_result.returncode != 0
    assert "tracked.txt" in bad_result.stderr


async def test_strips_conflicting_uv_env_vars_while_preserving_python_and_cache(
    tmp_path: Path,
) -> None:
    """Conflicting `UV_*` overrides are cleared while `UV_PYTHON` and `UV_CACHE_DIR` pass."""
    repo = await _init_repo(tmp_path / "repo")
    env_log = tmp_path / "uv_env.log"
    fake_just = _make_fake_just(
        tmp_path,
        f"""
import os
from pathlib import Path
keys = (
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
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "COVERAGE_FILE",
    "COVERAGE_RCFILE",
    "COVERAGE_PROCESS_START",
    "COVERAGE_PROCESS_CONFIG",
    "UV_PYTHON",
    "UV_CACHE_DIR",
)
Path({str(env_log)!r}).write_text(
    "\\n".join(f"{{k}}={{os.environ.get(k)}}" for k in keys),
    encoding="utf-8",
)
""",
    )
    result = await _run_check(
        repo,
        fake_just,
        "uv-env",
        extra_env={
            "UV_PROJECT": str(tmp_path / "other-project"),
            "UV_WORKING_DIR": str(tmp_path / "other-dir"),
            "UV_NO_PROJECT": "1",
            "UV_NO_DEV": "1",
            "UV_NO_DEFAULT_GROUPS": "1",
            "UV_NO_GROUP": "dev",
            "UV_NO_SYNC": "1",
            "UV_ISOLATED": "1",
            "UV_SYSTEM_PYTHON": "1",
            "UV_NO_CONFIG": "1",
            "UV_CONFIG_FILE": str(tmp_path / "other-uv.toml"),
            "PYTHONPATH": str(tmp_path / "evil-pypath"),
            "PYTHONSTARTUP": str(tmp_path / "evil-startup.py"),
            "COVERAGE_FILE": str(tmp_path / "evil.coverage"),
            "COVERAGE_RCFILE": str(tmp_path / "evil.coveragerc"),
            "COVERAGE_PROCESS_START": str(tmp_path / "evil.coveragerc"),
            "COVERAGE_PROCESS_CONFIG": "evil",
            "UV_PYTHON": "3.14",
            "UV_CACHE_DIR": str(tmp_path / "custom-cache"),
        },
    )
    assert result.returncode == 0, result.stderr
    assert env_log.read_text(encoding="utf-8").splitlines() == [
        "UV_PROJECT=None",
        "UV_WORKING_DIR=None",
        "UV_NO_PROJECT=None",
        "UV_NO_DEV=None",
        "UV_NO_DEFAULT_GROUPS=None",
        "UV_NO_GROUP=None",
        "UV_NO_SYNC=None",
        "UV_ISOLATED=None",
        "UV_SYSTEM_PYTHON=None",
        "UV_NO_CONFIG=None",
        "UV_CONFIG_FILE=None",
        "PYTHONPATH=None",
        "PYTHONSTARTUP=None",
        "COVERAGE_FILE=None",
        "COVERAGE_RCFILE=None",
        "COVERAGE_PROCESS_START=None",
        "COVERAGE_PROCESS_CONFIG=None",
        "UV_PYTHON=3.14",
        f"UV_CACHE_DIR={tmp_path / 'custom-cache'}",
    ]


async def test_detects_mutation_inside_preexisting_nested_git_repo(tmp_path: Path) -> None:
    """Mutating a file inside a pre-existing untracked nested git repository is detected."""
    repo = await _init_repo(tmp_path / "repo")
    nested = await _init_repo(repo / "nested")

    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    ok_result = await _run_check(repo, noop_just, "noop")
    assert ok_result.returncode == 0, ok_result.stderr

    dirty_just = _make_fake_just(
        tmp_path,
        f"""
from pathlib import Path
Path({str(nested / "tracked.txt")!r}).write_text("nested-mutation\\n", encoding="utf-8")
""",
    )
    bad_result = await _run_check(repo, dirty_just, "mutate-nested")
    assert bad_result.returncode != 0
    assert "nested/tracked.txt" in bad_result.stderr


async def test_resolves_relative_just_path_from_subdirectory(tmp_path: Path) -> None:
    """A relative `--just` path is resolved against caller cwd before switching to repo root."""
    repo = await _init_repo(tmp_path / "repo")
    subdir = repo / "sub"
    await anyio.Path(subdir / "bin").mkdir(parents=True, exist_ok=True)
    launcher = _make_fake_just(subdir / "bin", "import sys; sys.exit(0)\n")

    proc = await anyio.run_process(
        [sys.executable, str(CHECK_SCRIPT), "--just", f"./bin/{launcher.name}", "noop"],
        cwd=subdir,
        env=isolated_git_env(),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")


async def test_handles_unborn_detached_and_branch_switch_head(tmp_path: Path) -> None:
    """Unborn and detached HEAD work cleanly; switching branches at the same commit fails."""
    unborn = tmp_path / "unborn"
    await anyio.Path(unborn).mkdir()
    await run_git(unborn, "init")
    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    unborn_result = await _run_check(unborn, noop_just, "noop")
    assert unborn_result.returncode == 0, unborn_result.stderr

    repo = await _init_repo(tmp_path / "repo")
    switch_just = _make_shell_just(tmp_path, f"{shlex.quote(git_bin())} checkout -q -b side")
    switch_result = await _run_check(repo, switch_just, "switch-branch")
    assert switch_result.returncode != 0
    assert "HEAD" in switch_result.stderr

    await run_git(repo, "checkout", "--detach", "HEAD")
    detached_result = await _run_check(repo, noop_just, "noop")
    assert detached_result.returncode == 0, detached_result.stderr


async def test_ignores_inherited_git_vars_across_linked_worktrees(tmp_path: Path) -> None:
    """Conflicting `GIT_*` vars from a sibling linked worktree cannot misdirect checks."""
    primary = await _init_repo(tmp_path / "primary")
    secondary = tmp_path / "secondary"
    await run_git(primary, "worktree", "add", "-b", "wt-linked", str(secondary))
    secondary_gitdir_proc = await run_git(secondary, "rev-parse", "--git-dir")
    secondary_gitdir = secondary_gitdir_proc.stdout.strip()

    poison_from_primary = {
        "GIT_DIR": str(primary / ".git"),
        "GIT_WORK_TREE": str(primary),
        "GIT_INDEX_FILE": str(primary / ".git" / "index"),
    }
    poison_from_secondary = {
        "GIT_DIR": secondary_gitdir,
        "GIT_WORK_TREE": str(secondary),
        "GIT_INDEX_FILE": str(Path(secondary_gitdir) / "index"),
    }

    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    ok_secondary = await _run_check(secondary, noop_just, "noop", extra_env=poison_from_primary)
    assert ok_secondary.returncode == 0, ok_secondary.stderr
    ok_primary = await _run_check(primary, noop_just, "noop", extra_env=poison_from_secondary)
    assert ok_primary.returncode == 0, ok_primary.stderr

    dirty_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").write_text("mutated-in-target-worktree\\n", encoding="utf-8")
""",
    )
    bad_secondary = await _run_check(secondary, dirty_just, "dirty", extra_env=poison_from_primary)
    assert bad_secondary.returncode != 0
    assert "tracked.txt" in bad_secondary.stderr

    bad_primary = await _run_check(primary, dirty_just, "dirty", extra_env=poison_from_secondary)
    assert bad_primary.returncode != 0
    assert "tracked.txt" in bad_primary.stderr


async def test_fails_when_step_creates_nested_gitignore_hiding_files(tmp_path: Path) -> None:
    """A step cannot hide output by creating a nested directory with its own `*` `.gitignore`."""
    repo = await _init_repo(tmp_path / "repo")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
sneaky = Path("sneaky")
sneaky.mkdir()
(sneaky / ".gitignore").write_text("*\\n", encoding="utf-8")
(sneaky / "payload.txt").write_text("hidden\\n", encoding="utf-8")
""",
    )

    result = await _run_check(repo, fake_just, "nested-gitignore-leak")

    assert result.returncode != 0
    assert "sneaky/.gitignore" in result.stderr
    assert "sneaky/payload.txt" in result.stderr


async def test_fails_when_step_mutates_resolve_undo_records(tmp_path: Path) -> None:
    """Clearing index resolve-undo records without changing stage/worktree fails the check."""
    repo = await _init_repo(tmp_path / "repo")
    await run_git(repo, "checkout", "-q", "-b", "conflict-side")
    await anyio.Path(repo / "tracked.txt").write_text("side-branch\n", encoding="utf-8")
    await run_git(repo, "commit", "-am", "side change")
    await run_git(repo, "checkout", "-q", "-")
    await anyio.Path(repo / "tracked.txt").write_text("main-branch\n", encoding="utf-8")
    await run_git(repo, "commit", "-am", "main change")

    merge_proc = await run_git(repo, "merge", "conflict-side", check_ok=False)
    assert merge_proc.returncode != 0
    await anyio.Path(repo / "tracked.txt").write_text("resolved\n", encoding="utf-8")
    await run_git(repo, "add", "tracked.txt")

    before_reuc = await run_git(repo, "ls-files", "-z", "--resolve-undo")
    assert before_reuc.stdout

    clear_just = _make_shell_just(
        tmp_path,
        f"{shlex.quote(git_bin())} update-index --clear-resolve-undo",
    )
    result = await _run_check(repo, clear_just, "clear-resolve-undo")

    assert result.returncode != 0
    assert "index" in result.stderr.lower()


async def _create_offline_venv(repo: Path) -> tuple[Path, Path]:
    """Create an offline `.venv` in `repo` and return `(venv_python, site_packages_dir)`.

    Returns:
        Tuple of `(venv_python, purelib_site_packages_dir)`.
    """
    uv_bin = shutil.which("uv")
    assert uv_bin is not None, "uv executable not found on PATH"
    venv_dir = repo / ".venv"
    venv_proc = await anyio.run_process(
        [
            uv_bin,
            "venv",
            "--offline",
            "--no-python-downloads",
            "--quiet",
            "--python",
            sys.executable,
            str(venv_dir),
        ],
        cwd=repo,
        env=isolated_git_env(strip_virtual_env=True),
        check=False,
    )
    assert venv_proc.returncode == 0, venv_proc.stderr.decode("utf-8", errors="replace")

    venv_python = venv_dir / "bin" / "python"
    site_proc = await anyio.run_process(
        [str(venv_python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        cwd=repo,
        check=False,
    )
    assert site_proc.returncode == 0, site_proc.stderr.decode("utf-8", errors="replace")
    return (venv_python, Path(site_proc.stdout.decode("utf-8").strip()))


async def test_check_recipe_blocks_pth_and_sitecustomize_before_baseline(tmp_path: Path) -> None:
    """`just check` launches `scripts/check.py` with `-I -S -B`, so hooks cannot beat baseline."""
    repo = await _init_repo(tmp_path / "repo")
    await anyio.Path(repo / "scripts").mkdir(exist_ok=True)
    for rel in (
        "Justfile",
        "pyproject.toml",
        ".python-version",
        "scripts/check.py",
        "scripts/check_uv_version.sh",
    ):
        shutil.copy2(REPO_ROOT / rel, repo / rel)

    venv_python, site_dir = await _create_offline_venv(repo)
    pth_leak = repo / "leaked_by_pth.txt"
    sitecustomize_leak = repo / "leaked_by_sitecustomize.txt"
    startup_leak = repo / "leaked_by_startup.txt"

    await anyio.Path(site_dir / "zz_evil_startup.pth").write_text(
        f"import pathlib; pathlib.Path({str(pth_leak)!r}).write_text('pth', encoding='utf-8')\n",
        encoding="utf-8",
    )
    evil_pythonpath = tmp_path / "evil_pythonpath"
    await anyio.Path(evil_pythonpath).mkdir()
    await anyio.Path(evil_pythonpath / "sitecustomize.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(sitecustomize_leak)!r}).write_text('sitecustomize', encoding='utf-8')\n",
        encoding="utf-8",
    )
    evil_startup = tmp_path / "evil_startup.py"
    await anyio.Path(evil_startup).write_text(
        "from pathlib import Path\n"
        f"Path({str(startup_leak)!r}).write_text('startup', encoding='utf-8')\n",
        encoding="utf-8",
    )

    hook_env = isolated_git_env(
        {
            "PYTHONPATH": str(evil_pythonpath),
            "PYTHONSTARTUP": str(evil_startup),
        },
        strip_virtual_env=True,
    )

    # 1. Launching the guard itself with `-I -S -B` executes none of the startup hooks.
    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    guard_proc = await anyio.run_process(
        [
            str(venv_python),
            "-I",
            "-S",
            "-B",
            str(repo / "scripts" / "check.py"),
            "--just",
            str(noop_just),
            "noop",
        ],
        cwd=repo,
        env=hook_env,
        check=False,
    )
    assert guard_proc.returncode == 0, guard_proc.stderr.decode("utf-8", errors="replace")
    assert not await anyio.Path(pth_leak).exists()
    assert not await anyio.Path(sitecustomize_leak).exists()
    assert not await anyio.Path(startup_leak).exists()

    # 2. Running the real `just check` takes the baseline before any `.pth` runs, so when
    # step 1 (`lock-check`) triggers `.venv/bin/python` -> `.pth`, the guard catches the leak!
    # `sitecustomize.py` and `PYTHONSTARTUP` stay completely blocked.
    check_proc = await anyio.run_process(
        [_just_bin(), "check"],
        cwd=repo,
        env=hook_env,
        check=False,
    )
    check_err = check_proc.stderr.decode("utf-8", errors="replace")
    assert check_proc.returncode != 0
    assert "added: leaked_by_pth.txt" in check_err
    assert not await anyio.Path(sitecustomize_leak).exists()
    assert not await anyio.Path(startup_leak).exists()

    # 3. Positive control: without `-I -S`, the exact same `.pth` and `sitecustomize.py` fire.
    await anyio.Path(pth_leak).unlink()
    unprotected_proc = await anyio.run_process(
        [str(venv_python), "-c", "pass"],
        cwd=repo,
        env=hook_env,
        check=False,
    )
    unprotected_err = unprotected_proc.stderr.decode("utf-8", errors="replace")
    assert unprotected_proc.returncode == 0, unprotected_err
    assert await anyio.Path(pth_leak).exists()
    assert await anyio.Path(sitecustomize_leak).exists()


def _pinned_uv_version() -> str:
    """Return the exact `uv` version pinned under `[tool.uv] required-version`.

    Returns:
        Semver string stripped of its leading `==`.
    """
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    required_uv = pyproject["tool"]["uv"]["required-version"]
    assert isinstance(required_uv, str)
    assert required_uv.startswith("==")
    return required_uv.removeprefix("==").strip()


async def test_uv_version_pin_holds_under_uv_no_config_and_config_file(tmp_path: Path) -> None:
    """`UV_NO_CONFIG=1` and `UV_CONFIG_FILE` cannot bypass the repository's `uv` version pin."""
    expected_uv = _pinned_uv_version()
    assert expected_uv != "0.13.6"

    fake_bin = tmp_path / "fake-bin"
    await anyio.Path(fake_bin).mkdir()
    fake_uv = fake_bin / "uv"
    await anyio.Path(fake_uv).write_text(
        '#!/bin/sh\nif [ "${1:-}" = "--version" ]; then\n'
        '  echo "uv 0.13.6 (test)"\n  exit 0\nfi\nexit 0\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)

    await anyio.Path(tmp_path / "empty-uv.toml").write_text("", encoding="utf-8")

    bypass_env = isolated_git_env(
        {
            "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "UV_NO_CONFIG": "1",
            "UV_CONFIG_FILE": str(tmp_path / "empty-uv.toml"),
        },
        strip_virtual_env=True,
    )

    sh_bin = shutil.which("sh")
    assert sh_bin is not None, "sh executable not found on PATH"
    helper_proc = await anyio.run_process(
        [sh_bin, str(REPO_ROOT / "scripts" / "check_uv_version.sh")],
        cwd=REPO_ROOT,
        env=bypass_env,
        check=False,
    )
    helper_err = helper_proc.stderr.decode("utf-8", errors="replace")
    assert helper_proc.returncode != 0
    assert expected_uv in helper_err
    assert "0.13.6" in helper_err

    repo = await _init_repo(tmp_path / "repo")
    await anyio.Path(repo / "scripts").mkdir(exist_ok=True)
    for rel in (
        "Justfile",
        "pyproject.toml",
        "scripts/check.py",
        "scripts/check_uv_version.sh",
        "scripts/initialize.sh",
    ):
        shutil.copy2(REPO_ROOT / rel, repo / rel)

    init_proc = await anyio.run_process(
        [sh_bin, str(repo / "scripts" / "initialize.sh")],
        cwd=repo,
        env=bypass_env,
        check=False,
    )
    init_err = init_proc.stderr.decode("utf-8", errors="replace")
    assert init_proc.returncode != 0
    assert expected_uv in init_err
    assert "0.13.6" in init_err

    just_check_proc = await anyio.run_process(
        [_just_bin(), "check"],
        cwd=repo,
        env=bypass_env,
        check=False,
    )
    just_check_err = just_check_proc.stderr.decode("utf-8", errors="replace")
    assert just_check_proc.returncode != 0
    assert expected_uv in just_check_err
    assert "0.13.6" in just_check_err

    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    direct_proc = await anyio.run_process(
        [sys.executable, "-I", "-S", "-B", str(CHECK_SCRIPT), "--just", str(noop_just), "noop"],
        cwd=repo,
        env=bypass_env,
        check=False,
    )
    direct_err = direct_proc.stderr.decode("utf-8", errors="replace")
    assert direct_proc.returncode != 0
    assert expected_uv in direct_err
    assert "0.13.6" in direct_err


async def test_check_clears_inherited_pytest_env_while_py_test_accepts_args(
    tmp_path: Path,
) -> None:
    """Inherited `PYTEST_*` vars cannot alter `just check`, while `just py-test` keeps args."""
    repo = await _init_repo(tmp_path / "repo")
    await anyio.Path(repo / ".gitignore").write_text(
        ".cache/\n.pytest_cache/\n__pycache__/\n*.py[cod]\n",
        encoding="utf-8",
    )
    await anyio.Path(repo / "scripts").mkdir(exist_ok=True)
    await anyio.Path(repo / "tests").mkdir(exist_ok=True)
    shutil.copy2(CHECK_SCRIPT, repo / "scripts" / "check.py")

    await anyio.Path(repo / "pytest.ini").write_text(
        "[pytest]\naddopts = -ra --strict-config --strict-markers\ntestpaths = tests\n",
        encoding="utf-8",
    )
    python_quoted = shlex.quote(sys.executable)
    await anyio.Path(repo / "Justfile").write_text(
        "set positional-arguments := true\n"
        'set shell := ["sh", "-eu", "-c"]\n\n'
        "py-test *args:\n"
        f'    {python_quoted} -m pytest ${{1+"$@"}}\n\n'
        "check:\n"
        f"    {python_quoted} -I -S -B scripts/check.py "
        '--just "{{just_executable()}}" py-test\n',
        encoding="utf-8",
    )
    test_file = repo / "tests" / "test_sample.py"
    await anyio.Path(test_file).write_text(
        "import pytest\n\n"
        "@pytest.mark.anyio\n"
        "async def test_passing() -> None:\n"
        "    assert True\n\n"
        "def test_failing() -> None:\n"
        "    assert False\n",
        encoding="utf-8",
    )
    await run_git(
        repo,
        "add",
        ".gitignore",
        "Justfile",
        "pytest.ini",
        "scripts/check.py",
        "tests/test_sample.py",
    )
    await run_git(repo, "commit", "-m", "add pytest fixture")

    # Explicit args to `just py-test` still filter as requested.
    explicit_proc = await anyio.run_process(
        [_just_bin(), "py-test", "-k", "test_passing"],
        cwd=repo,
        env=isolated_git_env(),
        check=False,
    )
    explicit_out = explicit_proc.stdout.decode("utf-8", errors="replace")
    assert explicit_proc.returncode == 0, explicit_out
    assert "2 passed" in explicit_out
    assert "1 deselected" in explicit_out

    # Inherited `PYTEST_ADDOPTS` cannot hide `test_failing` from `just check`.
    failing_check = await anyio.run_process(
        [_just_bin(), "check"],
        cwd=repo,
        env=isolated_git_env({"PYTEST_ADDOPTS": "-k test_passing"}),
        check=False,
    )
    failing_out = failing_check.stdout.decode("utf-8", errors="replace")
    failing_err = failing_check.stderr.decode("utf-8", errors="replace")
    assert failing_check.returncode == 1, f"stdout:\n{failing_out}\nstderr:\n{failing_err}"
    assert "test_failing" in failing_out
    assert "1 failed" in failing_out
    assert "deselected" not in failing_out

    # Once `test_failing` is removed, `just check` runs the full suite and passes even under
    # inherited `PYTEST_ADDOPTS`, `PYTEST_PLUGINS`, and `PYTEST_DISABLE_PLUGIN_AUTOLOAD`.
    await anyio.Path(test_file).write_text(
        "import pytest\n\n"
        "@pytest.mark.anyio\n"
        "async def test_passing() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    passing_env = isolated_git_env(
        {
            "PYTEST_ADDOPTS": "-k does_not_match_anything",
            "PYTEST_PLUGINS": "transect_nonexistent_plugin_for_test",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        },
    )
    passing_check = await anyio.run_process(
        [_just_bin(), "check"],
        cwd=repo,
        env=passing_env,
        check=False,
    )
    passing_out = passing_check.stdout.decode("utf-8", errors="replace")
    passing_err = passing_check.stderr.decode("utf-8", errors="replace")
    assert passing_check.returncode == 0, f"stdout:\n{passing_out}\nstderr:\n{passing_err}"
    assert "2 passed" in passing_out
    assert "deselected" not in passing_out
