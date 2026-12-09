# 0003: Dependency pinning policy

## Status

Accepted

## Context

Reproducible builds and checks require every contributor and CI run to execute the same tool and package versions, while runtime metadata in `pyproject.toml` should stay compatible with compatible upgrades rather than freezing every runtime package to a single patch release in package metadata.

## Decision

- **Runtime dependencies** (`[project] dependencies` in `pyproject.toml`, currently empty during bootstrap) are declared as compatible version ranges.
- **Development tools** (`[dependency-groups] dev` in `pyproject.toml`) and the **build backend** (`[build-system] requires`, `hatchling`) use exact `==` pins. `uv` itself is exact-pinned under `[tool.uv] required-version`.
- **`uv.lock`** is the real pin for all direct and transitive dependencies resolved in development and builds. It is committed, updated only through `just lock` (`uv lock`), and never edited by hand. Every Python tool recipe runs through `uv run --frozen`, and `just lock-check` verifies `uv.lock` matches `pyproject.toml` offline.

## Consequences

- Every contributor and CI job runs the exact same versions of `ruff`, `mypy`, `pytest`, and locked dependencies, preventing silent lint or behaviour drift (especially with `ruff` linter preview enabled).
- Dependency bumps happen as explicit, reviewable diffs to `pyproject.toml` and `uv.lock`.
- `uv.lock` does not lock transitive `[build-system]` dependencies; only `hatchling` itself is exact-pinned there.
- Future container builds export locked runtime versions from `uv.lock` (`uv export --frozen --no-dev`), keeping deployed images pinned to the tested resolution.
