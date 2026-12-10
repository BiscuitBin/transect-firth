# Changelog

All notable changes to `transect-firth` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) using canonical [PEP 440](https://peps.python.org/pep-0440/) versions. While the major version is `0`, breaking changes may appear in minor releases. Nothing has been published yet, so there is no released version section.

## [Unreleased]

### Added

- Installable `transect-firth` package skeleton (`transect_firth.__version__` read from installed metadata, `py.typed`, Apache-2.0 licence metadata, zero runtime dependencies) and stdlib `argparse` CLI entry point supporting `--help`, `--version`, and `python -m transect_firth --version`.
- Self-contained developer toolchain (`uv`, `hatchling`, `just`, `just initialize`, `just format`, and offline read-only `just check` via `scripts/check.py`) with `ruff` (linter preview enabled, copyright notice enforcement), strict `mypy`, and `pytest` running async tests on both `asyncio` and `trio` through a shared `anyio_backend` fixture.
- Agent and contributor documentation (`AGENTS.md`, `CLAUDE.md`, `README.md`, `CONTRIBUTING.md`, `CHANGELOG.md`), Transect domain terminology (`docs/terminology.md`), and initial architecture decision records (`docs/decisions/`).
- Banned-import enforcement (`ruff.toml`, `scripts/ruff.toml`, `scripts/check_lockfile.py`), banned-rule suppression guards, structured-concurrency gates (dual-backend audit, `anyio.run` AST check, un-awaited coroutine guards), no-monkeypatch AST gate over `tests/`, positive-control fixtures and root-coverage checks (`scripts/check_py_lint.py`, `scripts/check_py_typecheck.py`), and decision records `0006` and `0007`.
- Vulnerability auditing (`just audit` running `uv audit --locked`, excluded from offline `just check`, and non-required `.github/workflows/audit.yml` on pull requests, Mondays, and `workflow_dispatch`), Renovate configuration (`renovate.json`) covering all pinned versions on an early-Monday Dependency Dashboard approval schedule with automerge disabled and manual-only Python versions, contract tests (`tests/test_audit_workflow.py`, `tests/test_renovate_config.py`), contributor documentation, and decision record `0009`.
- Allium specification gate pinned to `alliumpy==3.6.1.post1` (dev-only), root specification for the existing version entry point (`docs/specs/transect-firth.allium`), shared policy and version record (`docs/specs/spec-gate.toml`), offline `just spec-gate` recipe (`scripts/spec_gate.py`) in `just check` and `.pre-commit-config.yaml`, in-process and CLI specification tests (`tests/test_specs.py`), and decision record `0010`.
- Combined line-and-branch 95% coverage floor (`.coveragerc`, `just coverage`, single `coverage_floor` in `Justfile`, subprocess tracking across `asyncio` and `trio`, strict four-pattern exclusions rejecting `# pragma: no cover` / `# pragma: no branch` / bare `...`), hardened sdist allowlist excluding tickets, CI config, fixtures, scratch files, and container build files, and offline wheel smoke test (`scripts/wheel_smoke.py`, `just build`, `just wheel-smoke`).
- Module boundary and external-dependency enforcement with `tach` (`tach.toml`, `just boundaries`, `scripts/check_boundaries.py` positive controls, local `prek` hook, and decision record `0011`).
