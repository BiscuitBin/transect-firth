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
unexport UV_NO_CONFIG
unexport UV_CONFIG_FILE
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

# Verify uv.lock matches pyproject.toml and contains no denied packages, offline.
lock-check:
    uv lock --check --offline
    uv run --frozen --offline python scripts/check_lockfile.py

# ----------------------------------------------------------------- format ---

# Apply automatic Python lint fixes and formatting.
format:
    uv run --frozen ruff check --fix-only .
    uv run --frozen ruff format .

# ------------------------------------------------------------------ check ---

# Run ruff lint, format checks, suppression bans, and positive controls without modifying files.
py-lint:
    uv run --frozen ruff check .
    uv run --frozen ruff format --check .
    uv run --frozen python scripts/check_py_lint.py

# Run mypy in strict mode and verify root discovery and positive control.
py-typecheck:
    uv run --frozen mypy
    uv run --frozen python scripts/check_py_typecheck.py

# Run the test suite.
py-test *args:
    uv run --frozen pytest ${1+"$@"}

# Run every check offline, stopping at the first failure or worktree change.
# Verify uv's version directly, then invoke the worktree's `.venv/bin/python` directly with
# `-I -S -B` and cleared `PYTHONPATH`/`PYTHONSTARTUP` (bypassing `uv run`'s pre-launch
# interpreter probe, which runs site/.pth hooks) so no sync, editable build, `.pth` hook, or
# `sitecustomize` can run before `scripts/check.py` takes its baseline snapshot. Each guarded
# recipe runs its tools through `uv run --frozen`.
check:
    sh scripts/check_uv_version.sh
    test -x "{{UV_PROJECT_ENVIRONMENT}}/bin/python" || { printf '%s\n' 'check: .venv is not initialized; run just initialize first' >&2; exit 2; }
    env -u PYTHONPATH -u PYTHONSTARTUP UV_OFFLINE=1 "{{UV_PROJECT_ENVIRONMENT}}/bin/python" \
        -I -S -B scripts/check.py --just "{{just_executable()}}" \
        lock-check \
        py-lint \
        py-typecheck \
        py-test
