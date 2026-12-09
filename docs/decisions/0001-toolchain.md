# 0001: Toolchain (`uv`, `hatchling`, `just`, and `prek`)

## Status

Accepted

## Context

`transect-firth` is a Python HTTP receiver service (the MVP collector for Transect) developed across Linux and macOS (including Apple Silicon). Contributors and agents need reproducible, isolated per-worktree environments, a single offline entry point for checks that cannot silently mutate the worktree, and commit-time hooks that run the same hygiene checks as the repository-wide gate.

## Decision

- **Environment and packaging:** `uv` manages Python interpreters, per-worktree `.venv` directories, and `uv.lock`. Its exact version is pinned under `[tool.uv] required-version` in `pyproject.toml` and verified by `scripts/check_uv_version.sh` and `scripts/check.py`. `hatchling` (exact-pinned in `[build-system]`) builds the `src/transect_firth/` package.
- **Task runner and gate:** `just` (`Justfile`) is the single task interface. `just initialize` prepares a worktree via POSIX `scripts/initialize.sh`, and `just check` runs gate recipes offline (`UV_OFFLINE=1`, `uv run --frozen`) through `scripts/check.py`, stopping on the first failure or any difference remaining after a step in `HEAD`, the git index, or tracked/non-ignored files.
- **Commit hooks:** `prek` is the commit-hook runner (configured in bootstrap ticket 05, which also selects and pins `taplo` and updates this record with that choice), running report-only checks on commit and across the whole repository during `just check`.
- **Python quality tools:** `ruff` (linter preview enabled, `ALL` selected) handles linting and formatting, `mypy` runs in strict mode (no secondary type checker such as pyright, basedpyright, or ty), and `pytest` with the `anyio` plugin runs the test suite on both `asyncio` and `trio`.

## Consequences

- Contributors only install `git`, the pinned `uv`, and `just` globally; `just initialize` creates this worktree's `.venv` and warms caches (`uv` manages Python interpreters in its shared install directory, and bootstrap ticket 05 adds `prek` hook-environment preparation).
- Two git worktrees never share a virtual environment, preventing cross-branch state leaks.
- Pure-Python packaging with `hatchling` stays simple while the package itself contains no compiled extensions; adding native extensions later would require revisiting the build backend.
