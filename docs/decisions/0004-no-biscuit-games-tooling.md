# 0004: Self-contained tooling without `biscuit-games-tooling`

## Status

Accepted

## Context

Some sibling repositories route their check runners, linters, and validation helpers through an external Git-sourced package, `biscuit-games-tooling`. Depending on or copying from that package couples this repository's quality gates to external conventions, adds a Git dependency to the development environment, and complicates offline checks and version pinning.

## Decision

Do not depend on, copy from, or install `biscuit-games-tooling`. Keep `Justfile`, `scripts/check.py`, `scripts/initialize.sh`, `scripts/check_uv_version.sh`, and any future repository helper scripts self-contained in `transect-firth`, written against Python 3.14+ and POSIX `sh`.

## Consequences

- `just check` runs identically and offline on Python 3.14 and Python 3.15 with no external Git tooling dependency and no split dependency groups.
- Contributors and agents can read, test, and update repository checks directly in this repository without coordinating releases elsewhere.
- Shared conventions across sibling repositories are adopted deliberately through decision records rather than inherited implicitly from a shared package.
