# 0007: Test doubles and monkeypatching

## Status

Accepted

## Context

Mock libraries and unrestricted monkeypatching couple tests to internal call paths and private attributes instead of public contracts. Tests built around mocks often pass when production behaviour breaks, and break whenever internals are refactored. Meanwhile, `httpx` is unmaintained and `respx` only patches `httpx`, making both unsuitable for a project targeting `httpx2`.

## Decision

- **Why mocks are banned:** tests exercise real code through its public behaviour and fake only at system boundaries. There is no white-box testing.
- **No `unittest` or mock libraries:**
  - `ruff.toml` and `scripts/ruff.toml` ban `unittest`, `unittest.mock`, `mock`, `pytest_mock`, `asynctest`, `httpx`, and `respx` via `[lint.flake8-tidy-imports.banned-api]` (`TID251`).
  - Ruff's `PT` (`flake8-pytest-style`) rule family stays enabled through `select = ["ALL"]` with none ignored (verified against Ruff 0.17.6, including `PT009` for `unittest`-style assertions).
  - `just lock-check` inspects `uv.lock` (using PEP 503 name normalization) and fails if any direct or transitive distribution is in `mock`, `pytest-mock`, `asynctest`, `httpx`, `respx`, or `biscuit-games-tooling` (see also [decision 0004](0004-no-biscuit-games-tooling.md) and [decision 0005](0005-httpx2-over-httpx.md)).
- **What to use instead:**
  - **HTTP boundaries:** use `httpx2`'s own transports (see [decision 0005](0005-httpx2-over-httpx.md); the HTTP test harness arrives with the post-spike skeleton). Neither `respx` nor `respx2` is used: `httpx2`'s transports fake HTTP without patching (`respx` is statically banned in Ruff and `uv.lock`; `respx2` is disallowed by policy and code review).
  - **Other collaborators:** write a small hand-written fake implementing the boundary interface.
- **Monkeypatching only where nothing else works:**
  - Every use of the `monkeypatch` fixture (`monkeypatch.setattr`, `.setitem`, `.setenv`, `.delenv`, `.chdir`, `.syspath_prepend`, and the rest), any runtime reference or escape of `monkeypatch`, `monkeypatch.<attr>`, or `pytest.MonkeyPatch` (including a fixture returning or yielding `monkeypatch` or `monkeypatch.setenv`, or `MonkeyPatch.context()`), and every call or first-class reference to the builtins `setattr` or `delattr` anywhere under `tests/` (including `conftest.py` files) must carry a `# monkeypatch: <reason>` comment with a non-empty reason on the same line (or on the opening or closing line of a Ruff-formatted multiline call).
  - A first-party AST test enforces this rule across `tests/`; `src/` is not scanned. By design, when a fixture is explicitly marked with `# monkeypatch: <reason>` to return a patching callable (such as `monkeypatch.setenv`), that marked fixture is the audited policy-exception site; callers of that fixture do not repeat the marker on every invocation, and reviewers audit the fixture's scope and justification at definition time.

## Consequences

- Tests verify observable behaviour across public interfaces and explicit boundaries, staying resilient to internal refactoring.
- Adding a mock library or banned HTTP test double directly or transitively fails `just lock-check` and `just py-lint` before tests run.
- Any unavoidable monkeypatch in tests is self-documenting and visible during review through its `# monkeypatch: <reason>` marker.
