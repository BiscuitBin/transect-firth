# 0002: Python 3.14 floor, 3.15 tooling interpreter, and CI on both

## Status

Accepted

## Context

Unlike a library installed into arbitrary third-party environments, `transect-firth` is a deployed service whose runtime interpreter is under our control. It therefore does not need a wide multi-year Python compatibility floor. At the same time, some dependencies can be slow to publish binary wheels for the newest CPython release, so requiring only Python 3.15 immediately risks blocking dependency adoption.

## Decision

- Set the package floor to `requires-python = ">=3.14"` in `pyproject.toml`.
- Enforce Python 3.14 compatibility statically with `target-version = "py314"` in `ruff.toml` and `python_version = 3.14` in `mypy.ini`.
- Set `.python-version` to `3.15` as the default tooling and local development interpreter.
- Run CI on both Python 3.14 and Python 3.15 (configured in bootstrap ticket 09).
- Move either version deliberately by hand rather than through automated dependency updates.

## Consequences

- Code can rely on Python 3.14 standard-library features and typing semantics without older compatibility shims.
- Holding the floor at 3.14 leaves a safety margin for dependencies (such as DuckDB or ASGI stack packages) that ship 3.15 wheels later than CPython's release.
- Running the full `just check` gate on both 3.14 and 3.15 catches syntax or stdlib usage above 3.14 as well as incompatibilities on 3.15 early, with no split dependency groups.
