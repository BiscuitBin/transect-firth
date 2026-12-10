# 0011: Module boundaries with `tach`

## Status

Accepted

## Context

`transect-firth` is the MVP HTTP receiver (a first collector) for Transect. As receiver modules are added, keeping the command-line entry point cleanly separated from the core package prevents CLI argument parsing, process exit handling, or future CLI framework dependencies from leaking into importable library code. At the same time, every third-party import in `src/` must match a declared runtime dependency in `pyproject.toml`, and `python -m transect_firth` must delegate directly to the entry module without creating a core-to-entrypoint dependency.

## Decision

- **Adopt [`tach`](https://github.com/tach-org/tach) as an exact-pinned development dependency** (`tach==0.35.3` in `[dependency-groups].dev`, locked in `uv.lock`, never a runtime dependency), configured in [`tach.toml`](../../tach.toml).
- **Two layers, highest first (`layers = ["entrypoint", "core"]`):**
  - The `entrypoint` layer contains `transect_firth.cli` and `transect_firth.__main__`.
  - The `core` layer contains `transect_firth` (the rest of the package).
  - The entry point may depend on the core (and only through declared `[[interfaces]]`, currently `__version__`); the core may never depend on the entry point. This keeps the core importable and testable without pulling in CLI wiring or startup side effects, and lets `transect_firth.cli` remain the sole place calling `anyio.run` (see [decision 0006](0006-structured-concurrency.md)).
  - `exact = true`, `forbid_circular_dependencies = true`, `layers_explicit_depends_on = true`, `ignore_type_checking_imports = false`, and `root_module = "forbid"` ensure that every cross-layer dependency (including type-only imports) is declared, unused declarations fail, cycles are forbidden, and every file under `src/` belongs to a declared module. Extra modules, layers, or interfaces are added only as code needs them, in the same change as that code.
- **Keep `transect_firth.__main__` as its own module in `entrypoint`:** `transect_firth/__main__.py` exists solely to invoke `transect_firth.cli:main` for `python -m transect_firth`. If `__main__` were left inside the `transect_firth` core module, its import of `transect_firth.cli` would introduce a `core -> entrypoint` dependency inside the core. Declaring `transect_firth.__main__` separately in `entrypoint` with `depends_on = ["transect_firth.cli"]` keeps the layer boundary intact and prevents `__main__` from bypassing `cli` into `core`.
- **Ignore-directive hygiene and external dependency checking:**
  - `[rules]` sets `unused_ignore_directives = "error"` and `require_ignore_directive_reasons = "error"`, and `scripts/check_boundaries.py` additionally rejects missing, whitespace-only, or invisible `# tach-ignore` reasons (such as `# tach-ignore( )`), closing a gap where `tach 0.35.3` accepts whitespace inside `(...)`.
  - `tach check-external` fails on any undeclared third-party import in `src/` (including development-only dependencies such as `anyio`).
  - `unused_external_dependencies = "off"` during bootstrap because `[project].dependencies` is empty. **The ticket that adds the first runtime dependency must set `unused_external_dependencies = "error"` in `tach.toml` (and that ticket's specification must state this requirement when it is written).** `scripts/check_boundaries.py` also enforces this rule automatically whenever `[project].dependencies` is non-empty.
- **Closing `tach` static blind spots in package source (`src/`):**
  - Because `tach 0.35.3` scans only `.py` files, `scripts/check_boundaries.py` rejects `.pyi` stub files under package source roots until the boundary gate can check stub imports with the same rules (inline PEP 484 annotations in `.py` files plus `py.typed` remain supported).
  - Because `tach` only inspects static `import` statements and misses lazy dynamic loads (`importlib.import_module`, `__import__`, `importlib.util` / `importlib.machinery` spec loading, `runpy`, `zipimport`, etc.), `scripts/check_boundaries.py` rejects dynamic module loading in `src/` until a concrete need arises (while continuing to permit static `importlib.metadata` and `importlib.resources` imports).
- **Static enforcement paired with startup coverage:** `tach` and `scripts/check_boundaries.py` enforce internal layer/interface boundaries, external dependency declarations, and the source guards above statically across `src/` via `just boundaries` (wired into `just check` and into `.pre-commit-config.yaml` on Python, `tach.*`, `pyproject.toml`, and `requirements*.txt` changes, honoring active-index `staged` and `tracked` hook scopes and running positive controls on throwaway copies outside the worktree). `pytest.ini` passes `-p no:tach` to disable `tach`'s auto-loaded `pytest11` impact-analysis plugin so the full test suite always runs and never writes `.tach/` cache files. At runtime, the isolated stdlib-only import test (`tests/test_api.py`, running `python -I -S`) and the wheel smoke test (`scripts/wheel_smoke.py`, which also verifies `tach` is absent from the isolated wheel environment) provide **startup coverage** of packaging and top-level import/CLI startup rather than exhaustive runtime proof of every lazy code path — which is why dynamic module loading in `src/` is rejected statically until needed.

## Consequences

- Cross-layer imports (`core -> entrypoint`), undeclared third-party imports in `src/`, unexposed internal symbol imports across the core interface, `.pyi` stubs under `src/`, dynamic module loading in `src/`, and missing, whitespace-only, or stale `# tach-ignore` directives fail locally on commit (including against staged index blobs) and in `just check` offline.
- Throwaway-copy positive controls in `scripts/check_boundaries.py` verify on every `just boundaries` run that `tach.toml` has not been weakened or over-excluded across all `src/` Python modules and that the `.pyi`, dynamic-loading, and whitespace-ignore guards still fire, without mutating `src/`.
- Contributors adding a new module, layer, public core interface symbol, or runtime dependency update `tach.toml` in the same change; the first runtime dependency ticket flips `unused_external_dependencies` from `"off"` to `"error"`.
