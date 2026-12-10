# Contributing to transect-firth

## Prerequisites

Install these tools once on your machine:

- `git`
- [uv](https://docs.astral.sh/uv/) — manages Python interpreters, `.venv`, and `uv.lock`. Must match the exact `[tool.uv] required-version` pin in [pyproject.toml](pyproject.toml) (currently `0.13.13`, verified by [scripts/check_uv_version.sh](scripts/check_uv_version.sh))
- [just](https://just.systems/) — runs recipes defined in [Justfile](Justfile)

You do not need to pre-install Python; `uv` downloads the version named in [.python-version](.python-version) (`3.15`) automatically.

## Setup

Clone the repository and initialize this worktree's environment:

```sh
git clone https://github.com/BiscuitBin/transect-firth.git
cd transect-firth
just initialize
```

`just initialize` checks the `uv` version, syncs this worktree's `.venv` to [uv.lock](uv.lock), warms the build-backend and runtime-dependency caches, and prepares hook caches so subsequent checks can run completely offline. It needs the network and leaves tracked files untouched.

Run `just --list` to view all available recipes.

## Running the check

```sh
just check
```

`just check` verifies the `uv` version and runs every check recipe listed in [Justfile](Justfile) in order, offline (`UV_OFFLINE=1`) with inherited `PYTEST_*` and `COVERAGE_*` overrides cleared so the full suite and coverage floor run, stopping at the first failure. Before running, [scripts/check.py](scripts/check.py) snapshots `HEAD`, the git index, and every tracked and non-ignored untracked file and compares snapshots after each step; if any difference remains in the worktree or index, `just check` fails. Pre-existing uncommitted edits are allowed as long as checks leave them unchanged.

Checks must leave protected files alone. To apply automatic Python lint fixes and formatting, run:

```sh
just format
```

Then rerun `just check`. You can also run individual recipes from `just --list` while iterating.

### Testing on Python 3.14

`transect-firth` sets a Python 3.14 floor (`requires-python = ">=3.14"`) while [.python-version](.python-version) defaults local development to Python 3.15 (see [decision 0002](docs/decisions/0002-python-floor.md)). To run the check against Python 3.14 in the current worktree:

```sh
UV_PYTHON=3.14 just initialize
UV_PYTHON=3.14 just check
```

Run `just initialize` again afterwards to return `.venv` to the default Python 3.15 interpreter.

### Updating dependencies

Automated dependency updates arrive through [Renovate](renovate.json) on an early-Monday UTC schedule (`schedule:earlyMondays` with `updateNotScheduled: false`). Every update — regular dependency bumps, weekly [uv.lock](uv.lock) lockfile maintenance, and `vulnerabilityAlerts` suggestions — waits on the GitHub **Dependency Dashboard** issue for explicit maintainer approval before Renovate opens a pull request, and nothing merges automatically (`automerge: false`). Note that checking a Dependency Dashboard approval checkbox is an explicit schedule override in Renovate (opening that approved PR promptly rather than waiting for the next Monday window; see [decision 0009](docs/decisions/0009-vulnerability-audit-and-renovate.md)). Renovate tracks:

- Python runtime dependencies, dev dependencies, and the `hatchling` build-backend pin in [pyproject.toml](pyproject.toml), plus [uv.lock](uv.lock);
- `uv` across `[tool.uv] required-version` in [pyproject.toml](pyproject.toml), `astral-sh/setup-uv` in [.github/actions/setup/action.yml](.github/actions/setup/action.yml), and `ghcr.io/astral-sh/uv` in [Dockerfile](Dockerfile) (grouped together);
- `alliumpy` across [pyproject.toml](pyproject.toml) and [docs/specs/spec-gate.toml](docs/specs/spec-gate.toml) (grouped together);
- third-party `prek` hook commit SHAs (preserving `# vX.Y.Z` comments) in [.pre-commit-config.yaml](.pre-commit-config.yaml) and [.pre-commit-fix.yaml](.pre-commit-fix.yaml), with `markdownlint-cli2` grouped across both configs;
- `LYCHEE_VERSION` in [.pre-commit-config.yaml](.pre-commit-config.yaml) (grouped with the `lycheeverse/lychee` hook commit) and `TAPLO_VERSION` in [scripts/install_hooks.py](scripts/install_hooks.py);
- container base and builder image digests in [Dockerfile](Dockerfile) (`cgr.dev/chainguard/wolfi-base` and `ghcr.io/astral-sh/uv`, digest-pinned via `docker:pinDigests`);
- GitHub Actions commit digests across `.github/` and digest-pinned helper container images in [.github/workflows/release.yml](.github/workflows/release.yml);
- the pinned `rust-just` version in [.github/actions/setup/action.yml](.github/actions/setup/action.yml).

`requires-python` in [pyproject.toml](pyproject.toml), [.python-version](.python-version) ([decision 0002](docs/decisions/0002-python-floor.md)), and GitHub-hosted runner OS labels in [.github/workflows/ci.yml](.github/workflows/ci.yml) (`github-runner`, such as `ubuntu-24.04-arm`) are moved by hand only. When Renovate opens an update PR for `lycheeverse/lychee`, `tamasfe/taplo`, or `hadolint/hadolint`, update the pinned archive and binary SHA-256 checksums in [scripts/install_hooks.py](scripts/install_hooks.py) on that PR before merging so `just initialize` and CI verification succeed.

To update Python dependencies manually, edit [pyproject.toml](pyproject.toml), then run `just lock` (requires network) followed by `just sync` and `just check`. Never edit [uv.lock](uv.lock) by hand. See [decision 0003](docs/decisions/0003-dependency-pinning-policy.md) and [decision 0009](docs/decisions/0009-vulnerability-audit-and-renovate.md) for the pinning and update policy.

### Vulnerability audits

Run `just audit` (`uv audit --locked`, requires network) to check locked dependencies in [uv.lock](uv.lock) for known vulnerabilities. Because `just check` is offline-only, `just audit` stays outside `just check` and runs in [.github/workflows/audit.yml](.github/workflows/audit.yml) on pull requests, weekly on Mondays, and on demand (`workflow_dispatch`) as a non-required check (`check` in [.github/workflows/ci.yml](.github/workflows/ci.yml) remains the single required status check).

### Container image build and smoke test

Run `just image` and `just image-smoke` (requires Docker with Buildx and network; excluded from offline `just check`) to build the multi-stage Wolfi container image from the built wheel and locked runtime dependencies and verify `transect-firth --version`, non-root execution, and image hygiene:

```sh
just image
just image-smoke
```

`just image` defaults to the host Linux architecture (`linux/amd64` or `linux/arm64`) and accepts `--platform linux/amd64`, `--platform linux/arm64`, or `--platform linux/amd64,linux/arm64` (plus `--wheel`, `--dist-dir`, `--tag`, and `--oci-layout`). Multi-platform builds (`--platform linux/amd64,linux/arm64`) can export a single multi-arch OCI archive via `--oci-layout PATH` (loading a multi-platform index directly via `--load` requires a containerd-enabled Docker daemon). CI builds and smokes both `linux/amd64` and `linux/arm64` natively as part of the required `check` gate without pushing. See [decision 0012](docs/decisions/0012-container-image.md).

## Secondary worktrees

Work on one ticket per git worktree so branches and virtual environments stay isolated (replace `<slug>` and `<branch>` with your ticket slug and branch name):

```sh
git worktree add ../transect-firth-<slug> -b <branch> main
cd ../transect-firth-<slug>
just initialize
just check
```

Each worktree gets its own `.venv` when you run `just initialize` ([Justfile](Justfile) pins `UV_PROJECT_ENVIRONMENT` to the worktree's `.venv` and unexports `VIRTUAL_ENV`), so two worktrees never share an environment. When a branch is finished, remove the worktree from the primary checkout:

```sh
git worktree remove ../transect-firth-<slug>
```

## Layout and conventions

- **Source and tests:** Package code lives in `src/transect_firth/`, tests in `tests/`, and standalone repository scripts in `scripts/`.
- **Copyright headers:** Every Python file (package, tests, scripts, and fixtures) starts with the Apache-2.0 header (`# Copyright <year> Steven Cutting` and `# SPDX-License-Identifier: Apache-2.0`).
- **Tickets:** Tracked work tickets live in `.scratch/<feature>/issues/NN-slug.md`, with `**Status:**` and then `**Blocked by:**` directly under the title.
- **Scratch space:** Keep disposable notes, scripts, and temporary files in `ai_tmp/` (gitignored).
- **Terminology:** Names in code, docs, and the future API follow [docs/terminology.md](docs/terminology.md).
- **Decisions:** Architecture and tooling choices live in [docs/decisions/](docs/decisions/README.md).
- **Changelog:** Record notable changes under `Unreleased` in [CHANGELOG.md](CHANGELOG.md).
- **Agent instructions:** Rules for coding agents live in [AGENTS.md](AGENTS.md).

## License

Contributions are licensed under the Apache License, Version 2.0 ([LICENSE](LICENSE)).
