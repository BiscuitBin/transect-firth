# Agent instructions

`AGENTS.md` is the single source of agent instructions for `transect-firth` (`CLAUDE.md` contains only `@AGENTS.md`).

`transect-firth` is the MVP HTTP receiver (a first collector; see [docs/terminology.md](docs/terminology.md)) for [Transect](https://github.com/BiscuitBin/transect): the service that Transect's client pushes closed DuckDB database files to. It is not Transect's test receiver, which lives in Transect's own tests. [Ticket 01](.scratch/receiver/issues/01-build-the-first-receiver.md) built the first receiver: `transect-firth serve`, with the push route and `GET /healthz` ([docs/run-the-receiver.md](docs/run-the-receiver.md)). Its storage and limits are Proposed, not approved ([decision 0017](docs/decisions/0017-first-receiver.md)). Do not add receiver behaviour unless a ticket asks for it.

The push contract belongs to Transect ([ticket 45's request](https://github.com/BiscuitBin/transect/blob/0902c4d7/.scratch/client-spec/issues/45-decide-the-file-layouts-types-and-constraints.md#L306-L323), which changes ticket 40's hand-back, `BiscuitBin/transect` at `0902c4d7`). Any change to what Transect's client sends or expects is a Transect-side decision for the maintainer.

## Setup and definition of done

Run `just initialize` once in a fresh clone or worktree to prepare everything `just check` needs in that worktree (requires network; leaves tracked files untouched).

`Justfile` is the single interface for project tasks. Run `just --list` (or read [Justfile](Justfile)) for the current recipes instead of relying on a copy here.

"Done" means `just check` passes. `just check` runs offline, stops at the first failure, and compares snapshots after each step, failing if any difference remains in `HEAD`, the git index, or any tracked or non-ignored file. Checks must leave protected files alone; use `just format` (and any repair recipe listed by `just --list`) for automatic fixes. Never weaken, skip, or disable a check to make it pass.

## Worktrees, tickets, and scratch space

- **One worktree per ticket:** Create a separate git worktree and branch from `main` for each ticket, and run `just initialize` inside it so it gets its own `.venv`. See [CONTRIBUTING.md](CONTRIBUTING.md) for commands.
- **Tickets:** Tracked in `.scratch/<feature>/issues/NN-slug.md`, with `**Status:**` and then `**Blocked by:**` directly under the title. Edit only the ticket you are working on.
- **Scratch space:** Put disposable notes, scripts, and temporary outputs in `ai_tmp/` (gitignored). Never put agent scratch in `.scratch/` and never commit `ai_tmp/`.

## Code, testing, and tooling rules

- **Test-first:** Work test-first when adding or changing behaviour. Land behaviour, tests, and docs together.
- **Structured concurrency on `anyio` only:** Use `anyio` for tasks (every task in an `anyio` task group), threads (`anyio.to_thread`, `anyio.from_thread`, blocking portals), processes (`anyio.run_process`, `anyio.open_process`, `anyio.to_process`), and cancellation/timeouts (cancel scopes). Only `scripts/` may import `subprocess`. Never import `asyncio`, `trio`, `threading`, `_thread`, `concurrent.futures`, `concurrent.interpreters`, `multiprocessing`, or process-spawning `os`/`pty` helpers in `src/` or `tests/` (see [decision 0006](docs/decisions/0006-structured-concurrency.md)).
- **`pytest` only, no mocks, no white-box testing:** Never use `unittest`, `unittest.mock`, `mock`, `pytest-mock`, or `asynctest`, and do not write white-box tests. Fake only at the boundary: fake HTTP with `httpx2`'s own transports (never `httpx` or `respx`), and other collaborators with small hand-written fakes (see [decision 0007](docs/decisions/0007-test-doubles-and-monkeypatching.md)).
- **Monkeypatching:** Use only where nothing else works, and put `# monkeypatch: <reason>` with a non-empty reason on the same line.
- **Dynamic imports and aliasing:** Dynamic imports (`importlib.import_module`, `__import__`) and module-object aliasing (e.g. `platform = os; platform.system(...)`) of a banned API bypass static checks and are mandatory review items.
- **Suppressions:** Name the rule and give a reason: `# ruff: ignore[rule-name]  reason` (rule name, not code), `# type: ignore[code]  reason`. Never suppress banned-import (`banned-api` / `TID251`) or copyright-header (`missing-copyright-notice` / `CPY001`) rules.
- **No `biscuit-games-tooling`:** Do not depend on, copy from, or install `biscuit-games-tooling`.
- **Terminology, headers, pins, and decisions:** Use the domain terms in [docs/terminology.md](docs/terminology.md). Start every Python file with the Apache-2.0 copyright header (`# Copyright <year> Steven Cutting` / `# SPDX-License-Identifier: Apache-2.0`). Never hand-edit `uv.lock`; runtime dependencies use ranges and dev tools use exact pins in [pyproject.toml](pyproject.toml). Record consequential choices in [docs/decisions/](docs/decisions/README.md).

## Adversarial reviews

Before hand-back, every ticket asks for two adversarial reviews of the branch against `main`: Codex and Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose file hashes are checked unchanged afterwards. Each tool is the other's fallback if one cannot run (state why and quote the error in the hand-back). Reviewers check diffs for dynamic imports of banned modules as well as ticket-specific risks. Fix or rebut every finding and list each with its verdict and reviewer.

## Authorization

Stop and ask for explicit maintainer authorization before any of these actions:

- Pushing to a remote
- Opening (or merging) a pull request
- Changing GitHub settings
- Publishing a release or a container image

Authorization for one action does not authorize the next. Never read, print, or commit credentials.
