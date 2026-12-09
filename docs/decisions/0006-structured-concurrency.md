# 0006: Structured concurrency

## Status

Accepted

## Context

`transect-firth` is an asynchronous HTTP service built on `anyio`. Mixing `asyncio` and `trio` directly, spawning detached background tasks, starting unmanaged threads or subinterpreters, or launching processes outside structured lifecycles creates resource leaks, swallowed exceptions, and backend-specific bugs. Repository tooling scripts under `scripts/`, however, are synchronous maintenance utilities that invoke `git`, `just`, `ruff`, and `mypy` and are never part of the shipped package.

## Decision

- **`anyio` owns all concurrency** across `src/` and `tests/`:
  - **Tasks:** every concurrent task lives inside an `anyio` task group (`anyio.create_task_group()`) owned by its caller. Nothing spawns detached tasks or runs its own event loop; only the entry module (`transect_firth.cli`) may call `anyio.run`.
  - **Threads:** thread work goes through `anyio.to_thread.run_sync`, `anyio.from_thread`, and blocking portals, with capacity limits configured through `anyio`.
  - **Processes:** subprocess work goes through `anyio.run_process`, `anyio.open_process`, and `anyio.to_process`. `scripts/` alone may import `subprocess`, because scripts are synchronous repository tools and never part of the package.
  - **Cancellation and timeouts:** use `anyio` cancel scopes (`anyio.CancelScope`, `anyio.fail_after`, `anyio.move_on_after`).
- **Banned APIs:** `ruff.toml` enforces `[lint.flake8-tidy-imports.banned-api]` (`TID251`) over `src/` and `tests/` for `asyncio`, `trio`, `threading`, `_thread`, `concurrent.futures`, `concurrent.interpreters`, `multiprocessing`, `subprocess`, `os.fork`, `os.forkpty`, `os.system`, `os.popen`, the eight `os.spawn*` functions, `os.posix_spawn`, `os.posix_spawnp`, `pty.fork`, and `pty.spawn`.
  - **2026-12-09 maintainer decision:** `concurrent.interpreters` (added in Python 3.14), `pty.fork`, and `pty.spawn` were reviewed and added to the banned APIs in both `ruff.toml` and `scripts/ruff.toml`, each covered by a dedicated positive-control fixture.
- **Scripts exemption:** `scripts/ruff.toml` sets `extend = "../ruff.toml"` and repeats the `banned-api` table without `subprocess` (Ruff replaces `banned-api` rather than merging it, and a `per-file-ignores` entry for `banned-api` would lift every ban at once). Tests prove the two tables differ by `subprocess` alone and that no other Ruff configuration files or `[tool.ruff]` tables exist.
- **Enforcement gates:**
  - Ruff's `ASYNC` rule family stays enabled through `select = ["ALL"]` with none ignored.
  - No inline suppression (`# noqa`, `# ruff: noqa`, `# ruff: ignore[...]`, `# ruff: file-ignore[...]`, `# ruff: disable[...]`) or config ignore may silence `banned-api` (`TID251`) or `missing-copyright-notice` (`CPY001`).
  - Every async test runs on both `asyncio` and `trio` through the single shared `anyio_backend` fixture in `tests/conftest.py`; suite hooks fail the session if any async test does not execute on both backends or if any other test or `conftest.py` overrides or parametrizes `anyio_backend`.
  - A first-party AST test fails if `anyio.run` is called anywhere outside `transect_firth.cli` (including tests and scripts).
  - `pytest.ini` (`filterwarnings = error`) plus a session-finish leak check fail the suite on un-awaited coroutines.
- **What the bans do not cover:** third-party dependencies may use `asyncio` internally; the rule binds this repository's own code. Dynamic imports (`importlib.import_module`, `__import__`, `sys.modules` lookups) and indirect stdlib/C-module re-exports (`shutil.os`, `posix`, `_interpreters`, `_asyncio`, `socketserver.ThreadingTCPServer`) cannot be caught statically by `TID251` and remain explicit code-review items.

## Consequences

- Package and test code stays backend-agnostic and composable inside any caller's `anyio` task group or cancel scope.
- Positive-control fixtures in `tests/fixtures/py-lint-violation/` verify on every `just check` that every banned API, the `scripts/` exemption, and root discovery continue to fire.
- Reviewers check diffs for dynamic imports (`importlib.import_module`, `__import__`) that could reach banned concurrency modules.
