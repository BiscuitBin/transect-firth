set positional-arguments := true
set shell := ["sh", "-eu", "-c"]

# Do not let an activated virtualenv or uv override from another worktree leak into this one.
# Keep UV_PYTHON, UV_CACHE_DIR, and UV_PYTHON_INSTALL_DIR so CI and contributors can select
# the interpreter (e.g. UV_PYTHON=3.14) and cache directory.
unexport VIRTUAL_ENV
unexport UV_PROJECT
unexport UV_WORKING_DIR
unexport UV_NO_PROJECT
unexport UV_NO_DEV
unexport UV_NO_DEFAULT_GROUPS
unexport UV_NO_GROUP
unexport UV_NO_SYNC
unexport UV_ISOLATED
unexport UV_SYSTEM_PYTHON
export UV_PROJECT_ENVIRONMENT := justfile_directory() / ".venv"

# uv manages Python and the per-worktree .venv; uv.lock is the pin and
# pyproject.toml is the manifest. Every check runs offline through
# `uv run --frozen`, which never resolves or rewrites uv.lock.

default:
    @just --list

# ------------------------------------------------------------------ setup ---

# Prepare this worktree's environment. Never stages, commits, or pushes.
initialize:
    sh scripts/initialize.sh

# Sync this worktree's environment to uv.lock.
sync:
    uv sync --locked

# Re-resolve uv.lock from pyproject.toml.
lock:
    uv lock

# Verify uv.lock matches pyproject.toml without network access.
lock-check:
    uv lock --check --offline

# ----------------------------------------------------------------- format ---

# Apply automatic Python lint fixes and formatting.
format:
    uv run --frozen ruff check --fix-only .
    uv run --frozen ruff format .

# ------------------------------------------------------------------ check ---

# Run ruff lint and format checks without modifying files.
py-lint:
    uv run --frozen ruff check .
    uv run --frozen ruff format --check .

# Run mypy in strict mode.
py-typecheck:
    uv run --frozen mypy

# Run the test suite.
py-test *args:
    uv run --frozen pytest ${1+"$@"}

# Run every check offline, stopping at the first failure or worktree change.
# `--no-sync` avoids syncing or rebuilding the editable install before `scripts/check.py`
# takes its baseline worktree snapshot; guarded recipes run `uv run --frozen` afterwards.
check:
    UV_OFFLINE=1 uv run --frozen --no-sync python scripts/check.py --just "{{just_executable()}}" \
        lock-check \
        py-lint \
        py-typecheck \
        py-test
