# Architecture decisions

Short records of architectural and tooling choices that a future contributor might question.

## Format

Create a file named `NNNN-slug.md` using the next four-digit number. Never renumber existing accepted records. A `Proposed` record transitions in place to `Accepted` once approved by the maintainer (or `Superseded` if rejected or replaced); to change an `Accepted` decision, add a new record and mark the old one `Superseded` with a link to its replacement.

`Status` is one of `Proposed`, `Accepted`, or `Superseded`. Keep each record short and use this structure:

```markdown
# NNNN: Title

## Status

Proposed | Accepted | Superseded

## Context

Why this choice came up and what constraints apply.

## Decision

What we chose.

## Consequences

Trade-offs, costs, and what would prompt revisiting the choice.
```

Add each new record to the index below.

## Index

| Record | Status | Decision |
| --- | --- | --- |
| [0001](0001-toolchain.md) | Accepted | Toolchain: `uv`, `hatchling`, `just`, and `prek` |
| [0002](0002-python-floor.md) | Accepted | Python 3.14 floor, 3.15 tooling interpreter, and CI on both |
| [0003](0003-dependency-pinning-policy.md) | Accepted | Dependency pinning policy |
| [0004](0004-no-biscuit-games-tooling.md) | Accepted | Self-contained tooling without `biscuit-games-tooling` |
| [0005](0005-httpx2-over-httpx.md) | Accepted | Use `httpx2` instead of `httpx` |
| [0006](0006-structured-concurrency.md) | Accepted | Structured concurrency (`anyio` task groups, threads, processes, cancel scopes) |
| [0007](0007-test-doubles-and-monkeypatching.md) | Accepted | Test doubles and monkeypatching (no mocks; `httpx2` transports; hand-written fakes; `# monkeypatch:` marker) |
| [0008](0008-commit-hooks-and-text-hygiene.md) | Accepted | Commit hooks, secret scanning (`gitleaks` over `ripsecrets`), `taplo`, and text hygiene |
| [0009](0009-vulnerability-audit-and-renovate.md) | Accepted | Vulnerability audit (`just audit`, non-required workflow) and Renovate dependency updates |
| [0010](0010-allium-spec-gate.md) | Accepted | Allium specifications and the `alliumpy` spec gate |
| [0011](0011-module-boundaries-with-tach.md) | Accepted | Module boundaries and layers with `tach` |
| [0012](0012-container-image.md) | Accepted | Container image (`wolfi-base`, Python 3.15, non-root user, wheel-based multi-stage build) |
| [0013](0013-release-targets.md) | Accepted | Release targets (GHCR for the image, GitHub release for distributions, no PyPI) |
| [0014](0014-s3-compatible-store-for-uploads.md) | Proposed | Storage over the receiver's lifetime (local disk + split-table SQLite WAL ledger proposed in receiver spike 05; amended 2026-12-15: direct client uploads ruled out, storage direction open) |
| [0015](0015-server-stack-and-cli.md) | Accepted | HTTP server stack and command-line framework (`FastAPI` on `Anycorn`, `Typer`, `anyio[trio]` shipped, one-shot `anyio.open_process` DuckDB check, `httpx2.ASGITransport` tests) |
| [0016](0016-pact-for-the-push-contract.md) | Proposed | Pact for the push contract (amended 2026-12-15: Pact dropped; golden fixtures + cross-repo CI proposed in receiver spike 04, plan open) |
| [0017](0017-first-receiver.md) | Proposed | The first receiver (built, not approved: 0014's local disk + SQLite behind protocols, its limits, and its answers where the push contract is silent) |

### Planned records (owned by other tickets)

Other bootstrap and spike tickets author and number these records when they land (taking the next available `NNNN` number on rebase, adding the row to `## Index`, and removing their planned row below):

| Owner | Status when opened | Planned decision record |
| --- | --- | --- |
