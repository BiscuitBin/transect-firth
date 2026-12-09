# 02: Banned imports, structured concurrency, no-monkeypatch gate, positive controls

**Status:** ready-for-agent

**Blocked by:** 01 (Installable receiver package behind one green check)

**What to build:** The checks hold the project to its house rules, and they prove that they still fire, so an over-broad exclude or a broken config can't silently empty a gate. The rules:

- **anyio owns all concurrency.** Tasks live in anyio task groups. Threads go through `anyio.to_thread`, `anyio.from_thread` and blocking portals. Processes go through `anyio.run_process`, `anyio.open_process` and `anyio.to_process`. Nothing in `src` or `tests` uses asyncio, trio, threads or processes directly. `scripts/` alone may import `subprocess`.
- **pytest only, and no mocks.** Tests use pytest, never unittest. Tests exercise real code and fake only at the boundary: HTTP through httpx2's own transports, anything else through a small hand-written fake. There is no white-box testing.
- **Monkeypatching only with a reason.** Each use carries a `# monkeypatch: <reason>` marker, and a gate enforces it.
- **httpx2 only.** httpx is unmaintained, and respx only patches httpx.

The positive-control pattern comes from rove (`BiscuitBin/rove` at `615d093`) and pachinko_client (`631d48d`).

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No receiver behaviour yet: nothing takes, stores, confirms or refuses a file. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

## Banned imports (state these exactly)

The list is the maintainer's, approved 2026-12-08. Add to `ruff.toml`:

```toml
# Banned in src and tests. scripts/ruff.toml repeats this table without "subprocess"; a test
# proves the two tables differ by that entry alone.
[lint.flake8-tidy-imports.banned-api]
# Structured concurrency: anyio owns tasks, threads and processes (decision record).
"asyncio".msg = "Use anyio; every task lives in an anyio task group."
"trio".msg = "Use anyio; tests pick a backend through the anyio pytest plugin."
"threading".msg = "Use anyio.to_thread, anyio.from_thread or a blocking portal."
"_thread".msg = "Use anyio.to_thread, anyio.from_thread or a blocking portal."
"concurrent.futures".msg = "Use anyio.to_thread or anyio.to_process."
"multiprocessing".msg = "Use anyio.to_process or anyio.open_process."
"subprocess".msg = "Use anyio.run_process or anyio.open_process; only scripts/ may import it."
"os.fork".msg = "Use anyio.open_process."
"os.forkpty".msg = "Use anyio.open_process."
"os.system".msg = "Use anyio.run_process."
"os.popen".msg = "Use anyio.run_process or anyio.open_process."
"os.spawnl".msg = "Use anyio.open_process."
"os.spawnle".msg = "Use anyio.open_process."
"os.spawnlp".msg = "Use anyio.open_process."
"os.spawnlpe".msg = "Use anyio.open_process."
"os.spawnv".msg = "Use anyio.open_process."
"os.spawnve".msg = "Use anyio.open_process."
"os.spawnvp".msg = "Use anyio.open_process."
"os.spawnvpe".msg = "Use anyio.open_process."
"os.posix_spawn".msg = "Use anyio.open_process."
"os.posix_spawnp".msg = "Use anyio.open_process."
# Test tools: pytest only, and no mocks (decision record).
"unittest".msg = "Use pytest; unittest is not used in this project."
"unittest.mock".msg = "Do not mock; fake at the boundary: httpx2 transports, or a small fake."
"mock".msg = "Do not mock; fake at the boundary: httpx2 transports, or a small fake."
"pytest_mock".msg = "Do not mock; fake at the boundary: httpx2 transports, or a small fake."
"asynctest".msg = "Use pytest with the anyio plugin; asynctest is built on unittest."
# HTTP.
"httpx".msg = "Use httpx2; httpx is unmaintained."
"respx".msg = "Fake HTTP with httpx2's own transports; respx only patches httpx."
```

`os.spawn*` and `os.posix_spawn*` are spelled out: the eight `os.spawn` functions and the two `os.posix_spawn` functions that CPython's `os` module defines on macOS.

Checked 2026-12-08 against ruff 0.17.6 on a scratch package, with this table and ticket 01's `ruff.toml` exactly as written; re-verify at pickup:

- A key with a wildcard, `"os.spawn*"`, bans nothing: `os.spawnv()` passed. Keys are exact names.
- Under `src`, `import subprocess`, `from concurrent.futures import ThreadPoolExecutor`, `from unittest import mock`, `os.spawnvp(...)` and `os.posix_spawnp(...)` are each reported. Under `scripts/`, the same file reports all but `subprocess`.

- A banned module also bans its submodules and `from` imports. `from asyncio import sleep` is reported, and so is `import threading as t`.
- A banned member such as `os.fork` fires on the attribute call `os.fork()`, not only on an import.
- A nested `scripts/ruff.toml` with `extend = "../ruff.toml"` and its own `banned-api` table **replaces** the root's table for files under `scripts/`; it does not merge with it. The root's `per-file-ignores` still apply there.
- A `per-file-ignores` entry for `banned-api` (TID251) would lift every ban at once, so it is not used.

`scripts/ruff.toml` holds `extend = "../ruff.toml"` and the root's table without the `subprocess` entry, with a comment saying why the table is repeated.

- [ ] The bans above are in place, each with its message, in both configs
- [ ] A test proves the scripts table equals the root table minus `subprocess`: same keys, same messages
- [ ] A test proves the only ruff configuration files are `ruff.toml` and `scripts/ruff.toml`: no other `ruff.toml` or `.ruff.toml` anywhere in the repo, and no `[tool.ruff]` table in any `pyproject.toml`. A nested config replaces the ban table, so a stray one under `src` or `tests` would empty the bans there
- [ ] Python 3.14 adds `concurrent.interpreters`, and `pty.fork` and `pty.spawn` also start processes. None is on the approved list. Ask the maintainer whether to add them; don't add them unasked, and record the answer in the decision record
- [ ] No mock library (`mock`, `pytest-mock` or any other) is a dependency, direct or development
- [ ] A check reads `uv.lock` and fails if any resolved distribution, direct or transitive, is on a deny list: `mock`, `pytest-mock`, `asynctest`, `httpx`, `respx`, `biscuit-games-tooling`. Names are compared after normalisation, and a control proves it
- [ ] No suppression may silence `banned-api` (TID251) or `missing-copyright-notice` (CPY001). A check fails on any suppression that names either rule by code, by name or by a prefix that covers it (`TID`, `TID2`, `CPY`). It covers every form: `# noqa`, `# ruff: noqa`, `# ruff: ignore[...]`, `# ruff: file-ignore[...]` and `# ruff: disable[...]`, and `per-file-ignores` in both configs. The plain `noqa` forms are already reported by `noqa-comments` (RUF105), but the check covers them too, so it doesn't depend on a preview rule. A control proves each form is caught
- [ ] Dynamic imports (`importlib.import_module`, `__import__`) of a banned module are a review item: `AGENTS.md` names them (ticket 03), and the review prompts include them
- [ ] Ruff's `PT` (flake8-pytest-style) and `ASYNC` rule families stay on through `ALL`, with none ignored. Don't list specific codes from them in docs unless they've been checked against the pinned ruff

## Structured concurrency

- [ ] Every async test runs on both asyncio and trio, through ticket 01's shared backend fixture. A suite-level check fails the session if any async test didn't run on both backends, or if any test or conftest other than the shared one overrides `anyio_backend` or parametrises it
- [ ] A first-party AST check, run as a test, fails if `anyio.run` is called anywhere but the entry module, `transect_firth.cli`, however it was imported (`from anyio import run` included). Tests included: no test runs a coroutine outside the plugin. At bootstrap the entry module is synchronous and calls nothing, so the check passes vacuously until it does
- [ ] An un-awaited coroutine in a test fails the suite. pytest's `filterwarnings = error` should make this so; a control proves it, or the hand-back says what's needed instead
- [ ] A decision record covers structured concurrency:
  - Every task lives in an anyio task group owned by its caller. Nothing spawns detached tasks or runs its own event loop; only the entry module calls `anyio.run`.
  - Threads: `anyio.to_thread.run_sync`, `anyio.from_thread` and blocking portals, with capacity limits set through anyio.
  - Processes: `anyio.run_process`, `anyio.open_process` and `anyio.to_process`. `scripts/` may use `subprocess`, because they are synchronous repository tools and never part of the package.
  - Cancellation and timeouts use anyio cancel scopes.
  - What the bans don't cover: dependencies may use asyncio internally; the rule binds this repo's code.

## Test doubles and monkeypatching

- [ ] A first-party AST check, run as a test over `tests/` (conftest files included), fails on any of these unless the same line carries a `# monkeypatch: <reason>` marker with a non-empty reason:
  - a call through the `monkeypatch` fixture (`monkeypatch.setattr`, `.setitem`, `.setenv`, `.delenv`, `.chdir`, `.syspath_prepend` and the rest);
  - any use of `pytest.MonkeyPatch`, including `MonkeyPatch.context()`;
  - a call of the builtins `setattr` or `delattr`. The approved rule names `setattr` on a module or class; an AST check can't always tell the target's type, so in tests every such call needs the marker. `src` is not scanned.
- [ ] Controls prove each form is caught without a marker, and that a marker with an empty reason is caught too
- [ ] A decision record covers test doubles:
  - why mocks are banned: tests exercise real code through its public behaviour, and fake only at the boundary;
  - what to use instead: httpx2's own transports for HTTP (the harness comes with the post-spike skeleton), and a small hand-written fake for anything else;
  - monkeypatching only where nothing else works, each with its marker and reason;
  - no respx or respx2: httpx2's transports fake HTTP without patching.

If the decisions folder doesn't exist yet (ticket 03 owns its index), create it with the short Status, Context, Decision, Consequences format, and add this ticket's records so 03 can index them.

## Positive controls

- [ ] Deliberately broken fixtures live in one folder, `tests/fixtures/py-lint-violation`, which `extend-exclude` in `ruff.toml` and `exclude` in `mypy.ini` keep out of normal discovery, but which the recipes check explicitly by name. Leave ruff's `force-exclude` at its default so the named fixtures still run. The fixtures carry the copyright notice, so each fails only where intended
- [ ] `just py-lint` fails unless ruff exits 1 on the ruff fixtures and reports every code below. It matches on the `code` field of `--output-format json`, because concise output prints rule names:
  - `F401`: an unused import;
  - `E501`: a line over 99 characters;
  - `CPY001`: a missing notice, a wrong holder, a missing SPDX line, and the notice inside a docstring, in separate fixtures;
  - `PT009`: a unittest-style assertion;
  - `TID251`: one fixture for each banned module and each banned `os` member, each named in the output. The `os` members are called as attributes (`os.fork()`), not only imported.
- [ ] The scripts exemption has controls too. Run with `--config scripts/ruff.toml`, ruff reports no `TID251` on a fixture that imports `subprocess`, and still reports `TID251` on one that imports `asyncio`. The control matches on `TID251` alone: under `tests/` the `scripts/**` ignores don't apply, so the `subprocess` fixture still gets `suspicious-subprocess-import` (S404) (checked 2026-12-08 against ruff 0.17.6)
- [ ] `just py-lint` also fails unless `ruff check --show-files` lists a known real file from each root: the package `__init__.py`, the entry module, a test file and a script. `just py-typecheck` proves the same for mypy's file list. An over-broad exclude then can't silently drop a root
- [ ] `just py-typecheck` fails unless mypy exits 1 (type errors), not 2 (a usage or I/O error), on its fixture, and reports a diagnostic only strict mode produces (for example `no-untyped-def`) at the expected line. An unrelated error doesn't count
- [ ] `just check` stays offline and green

## Before hand-back

- [ ] Rebase onto the current `main`. Resolve conflicts in shared files (`uv.lock`, `Justfile`, `ruff.toml`, `scripts/ruff.toml`, `tach.toml`, the hook configs, the check sequence) by keeping every gate already on `main`, then re-run `just check`
- [ ] Request two adversarial reviews of the branch against `main`: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Fix or rebut each finding, and list each with its verdict and its reviewer. Ask the reviewers for ways to reach a banned module the bans miss, including dynamic imports
- [ ] The hand-back shows each new gate and control failing on a deliberate violation (or when its fixture is "fixed"), then passing once it is restored
