# transect-firth

`transect-firth` is the MVP HTTP receiver (a first collector; see [docs/terminology.md](docs/terminology.md)) for [Transect](https://github.com/BiscuitBin/transect): the service that Transect's client pushes closed DuckDB database files to. It is separate from Transect's test receiver, which lives inside Transect's own test suite.

## Status

Early development. `transect-firth serve` is a first receiver: it accepts, checks, stores and confirms database files, on one machine with a local disk. The maintainer has not approved its storage or its limits yet ([decision 0017](docs/decisions/0017-first-receiver.md)). It has no sign-in, no TLS, no metrics, and nothing that clears stored files out.

## Push contract

The wire and file contract is defined in Transect's ticket 40 hand-back as ticket 45 changed it ([`BiscuitBin/transect` at `0902c4d7`](https://github.com/BiscuitBin/transect/blob/0902c4d7/.scratch/client-spec/issues/45-decide-the-file-layouts-types-and-constraints.md#L306-L323)). Changes to that contract are Transect-side decisions owned by the maintainer.

## Run from source

Prerequisites: `git`, [uv](https://docs.astral.sh/uv/) (at the exact version pinned under `[tool.uv] required-version` in [pyproject.toml](pyproject.toml), currently `0.13.13`), and [just](https://just.systems/). `uv` manages the Python interpreter (from [.python-version](.python-version)) and the per-worktree virtual environment automatically.

```sh
git clone https://github.com/BiscuitBin/transect-firth.git
cd transect-firth
just initialize
.venv/bin/transect-firth --help
.venv/bin/transect-firth --version
.venv/bin/python -m transect_firth --version
.venv/bin/transect-firth serve --data-dir ./ai_tmp/data
```

`just initialize` prepares this worktree's `.venv` synced to [uv.lock](uv.lock) (requires network; leaves tracked files untouched). Invoking `.venv/bin/transect-firth` or `.venv/bin/python` directly uses this worktree's environment regardless of shell `VIRTUAL_ENV` or `UV_PROJECT_ENVIRONMENT` settings. [Run the receiver](docs/run-the-receiver.md) explains `serve`, its answers and what it stores.

## Development

After `just initialize`, run the offline check suite:

```sh
just check
```

Run `just --list` to see all available recipes.

- [CONTRIBUTING.md](CONTRIBUTING.md) — setup, running the check, and working with secondary worktrees
- [CHANGELOG.md](CHANGELOG.md) — notable changes recorded in Keep a Changelog format
- [docs/run-the-receiver.md](docs/run-the-receiver.md) — running the receiver, reading its answers and seeing what it stored
- [docs/terminology.md](docs/terminology.md) — domain vocabulary shared with Transect
- [docs/decisions/README.md](docs/decisions/README.md) — architecture and tooling decision records
- [docs/release.md](docs/release.md) — release dry-run and publishing runbook
- [AGENTS.md](AGENTS.md) — instructions for coding agents

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE).
