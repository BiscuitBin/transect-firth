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

# Coverage floor over src/transect_firth/**: coverage's total, lines and branches
# combined (--fail-under), not a separate floor for each. Lower the complexity,
# not the number.
coverage_floor := "95"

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

# Install the shared pre-commit hook and warm hook caches for offline checks.
install-hooks:
    uv run --frozen python scripts/install_hooks.py

# ----------------------------------------------------------------- format ---

# Apply automatic Python lint fixes and formatting (also run by fix).
format:
    uv run --frozen ruff check --fix-only .
    uv run --frozen ruff format .

# Apply all automatic repairs (Python, TOML, whitespace, line endings, and Markdown).
fix: format
    uv run --frozen python scripts/check_toml.py --format
    -uv run --frozen prek run --all-files --config .pre-commit-fix.yaml
    uv run --frozen prek run --all-files --config .pre-commit-fix.yaml

# ------------------------------------------------------------------ check ---

# Scan tracked, staged, and non-ignored untracked files for secrets with redacted output.
secret-scan:
    uv run --frozen python scripts/secret_scan.py

# Run ruff lint, format checks, suppression bans, and positive controls without modifying files.
py-lint:
    uv run --frozen ruff check .
    uv run --frozen ruff format --check .
    uv run --frozen python scripts/check_py_lint.py

# Run mypy in strict mode and verify root discovery and positive control.
py-typecheck:
    uv run --frozen mypy
    uv run --frozen python scripts/check_py_typecheck.py

# Run ruff checks scoped to staged files on commit or tracked files in `just lint`.
py-lint-hook:
    uv run --frozen python scripts/check_hook_scope.py py-lint

# Run mypy checks scoped to staged files on commit or tracked files in `just lint`.
py-typecheck-hook:
    uv run --frozen python scripts/check_hook_scope.py py-typecheck

# Run tach module boundaries, external dependency checks, and positive controls offline.
boundaries:
    uv run --frozen --offline python scripts/check_boundaries.py

# Check TOML formatting and lint rules offline without honoring document schemas.
toml-check:
    uv run --frozen python scripts/check_toml.py

# Run the Allium specification gate offline over docs/specs/ (or optional paths).
spec-gate *paths:
    uv run --frozen --offline python scripts/spec_gate.py ${1+"$@"}

# Run all pre-commit hooks across the repository without modifying files.
lint:
    uv run --frozen python scripts/install_hooks.py --verify-lychee
    uv run --frozen python scripts/install_hooks.py --verify-hadolint
    TRANSECT_FIRTH_HOOK_SCOPE=tracked uv run --frozen prek run --config .pre-commit-config.yaml --all-files

# Run the test suite (uncovered, for quick local iteration).
py-test *args:
    uv run --frozen pytest ${1+"$@"}

# Run the test suite under coverage and enforce the combined line-and-branch floor.
coverage:
    #!/bin/sh
    set -eu
    rcfile={{quote(justfile_directory() / ".coveragerc")}}
    tmp_base=${TMPDIR:-/tmp}
    tmpdir=$(mktemp -d "${tmp_base%/}/transect-firth-coverage.XXXXXX")
    trap 'rm -rf "$tmpdir"' EXIT
    for var in $(env | awk -F= '/^COVERAGE_[A-Za-z0-9_]+=/ { print $1 }'); do
        unset "$var"
    done
    unset COVERAGE_FILE COVERAGE_RCFILE COVERAGE_PROCESS_START COVERAGE_PROCESS_CONFIG COVERAGE_FORCE_CONFIG
    export COVERAGE_FILE="$tmpdir/.coverage"
    uv run --frozen coverage erase --rcfile="$rcfile"
    uv run --frozen coverage run --rcfile="$rcfile" -m pytest
    uv run --frozen coverage combine --rcfile="$rcfile" --quiet
    uv run --frozen coverage report --rcfile="$rcfile" --fail-under "{{coverage_floor}}"

# Build the source distribution and wheel into dist/, clearing stale artifacts first.
build:
    rm -rf dist
    uv build --offline --no-python-downloads --no-create-gitignore --out-dir dist

# Build wheel and sdist into a fresh temp dir and smoke-test them offline,
# or pass `--dist-dir DIR` / `--wheel PATH [--sdist PATH]` for pre-built artifacts.
wheel-smoke *args:
    uv run --frozen python scripts/wheel_smoke.py ${1+"$@"}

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
        secret-scan \
        lock-check \
        py-lint \
        py-typecheck \
        boundaries \
        toml-check \
        spec-gate \
        lint \
        coverage \
        wheel-smoke

# ------------------------------------------------------------------ audit ---

# Check locked dependencies for known vulnerabilities (requires network; excluded from check).
audit:
    uv audit --locked

# -------------------------------------------------------------- container ---

# Build the container image from the wheel and locked runtime dependencies (excluded from check).
image *args:
    sh scripts/check_uv_version.sh
    uv run --no-project python scripts/container_image.py build ${1+"$@"}

# Smoke-test a built container image for version, non-root user, and hygiene (excluded from check).
image-smoke *args:
    sh scripts/check_uv_version.sh
    uv run --no-project python scripts/container_image.py smoke ${1+"$@"}
