# 0010: Allium specifications and the `alliumpy` spec gate

## Status

Accepted

## Context

`transect-firth` specifies its externally observable behaviour before building receiver features, so changes to CLI behaviour, public Python APIs, and future HTTP push handling are reviewed against a machine-checked specification rather than drifting in prose. The push wire contract itself belongs to Transect (`BiscuitBin/transect` at `7937dd9`), while `transect-firth`'s own specifications describe the receiver's behaviour against that contract (currently only the version and help entry point).

The checker is `alliumpy` (`BiscuitBin/alliumpy`, PyPI `alliumpy`), exact-pinned as a development dependency at `3.6.1.post1`, which wraps upstream `allium-tools` `3.6.1` and adds the `alliumpy gate` command (`--fail-on`, `--fail-on-findings`, `--format github|text`) and the in-process `alliumpy.check` / `alliumpy.analyse` API (`Report`, `FileReport`, `Finding`, `AlliumError`), alongside `parse`, `Diagnostic`, and `ALLIUM_VERSION`.

Four tool and language constraints apply:

1. **Threshold and findings policy:** By default, `alliumpy gate` fails on `warning` diagnostics but allows `analyse` findings to pass. Relying on implicit defaults hides policy changes and lets unreachable transitions, deadlocks, or missing producers accumulate in specs.
2. **Typer transitive dependency constraint:** The `alliumpy==3.6.1.post1` wheel declares `typer>=0.29.2,<0.30` (bringing `pydantic`, `pydantic-core`, `rich`, `shellingham`, and `annotated-doc` into the development environment). While `alliumpy` is installed in the project environment, any Typer version the receiver adopts is constrained by that range (receiver spike 02 chooses the receiver's CLI framework).
3. **Empty external entity placeholders:** Upstream's checker (`allium-tools` `3.6.1`) emits warnings (`allium.externalEntity.missingSourceHint` and `allium.entity.unused`) on an empty `external entity X {}` placeholder in a module without a governing `use` import, so such a placeholder fails a `--fail-on warning` gate.
4. **Checker panics hide sibling results:** If any single `.allium` specification crashes upstream's checker (for example, the known `allium-parser` `3.6.1` UTF-8 boundary panic on top-level `identifier/<non-ASCII>`), `alliumpy gate` exits `3` and prints no report for the other specification files in the same run.

## Decision

- **What specs decide and spec-first workflow:** Allium specifications under `docs/specs/` (starting with the root specification `docs/specs/transect-firth.allium`) are the behavioural specification for `transect-firth`'s user-visible surfaces (CLI flags, exit statuses, stdout/stderr contracts, public package exports, and later receiver HTTP behaviour). Any user-visible change updates the specification under `docs/specs/` first, alongside tests and implementation. Specs do not duplicate developer tooling, CI policy, or Transect's upstream push-contract ownership.
- **Exact-pinned dev-only `alliumpy` with one shared record:** Pin `alliumpy==3.6.1.post1` (including the `.postN` suffix) in `[dependency-groups] dev` only — never in `[project] dependencies`. Record the shared policy (`fail_on = "warning"`, `fail_on_findings = true`) and both expected versions (`distribution_version = "3.6.1.post1"`, `allium_version = "3.6.1"`) once in `docs/specs/spec-gate.toml`. The canonical target directory (`docs/specs/`) is fixed in code so config edits cannot redirect the gate away from it.
- **Both `--fail-on warning` and `--fail-on-findings` enabled:** `just spec-gate` runs `alliumpy gate` offline through `scripts/spec_gate.py`, reading `docs/specs/spec-gate.toml`, passing `--fail-on warning` explicitly (never relying on an implicit default), passing `--fail-on-findings`, switching `--format github` when `GITHUB_ACTIONS` is set (and `--format text` otherwise), accepting optional paths, and passing `alliumpy gate`'s exit status (`0`, `1`, `2`, `3`) through unmasked. Both `warning` diagnostics and `analyse` findings fail the gate so specifications remain warning-free and structurally sound, while `info` diagnostics still pass. Before invoking `alliumpy gate` on `docs/specs/`, `scripts/spec_gate.py` rejects symlinks and git-ignored `.allium` files so inputs outside `just secret-scan`'s scanned set cannot reach Allium diagnostics.
- **Dual enforcement (CLI gate, in-process pytest, and commit hook):**
  - `just check` runs `just spec-gate` offline.
  - `tests/test_specs.py` calls `alliumpy.check`, `alliumpy.analyse`, and `alliumpy.parse` in process over the canonical `docs/specs/` tree using the same `docs/specs/spec-gate.toml` record, verifies report `status == 0`, empty `stderr`, exact non-empty file coverage, shared severity threshold, zero findings, `AlliumError` failure, and pinned versions (`ALLIUM_VERSION` and distribution metadata).
  - `.pre-commit-config.yaml` runs a local `spec-gate` hook (`just spec-gate`, `pass_filenames: false`, `always_run: true`) after secret scanning; during commits (`TRANSECT_FIRTH_HOOK_SCOPE=staged`), `scripts/spec_gate.py` inspects the active Git index diff so `.allium` or `docs/specs/` additions, edits, deletions, and renames out of `docs/specs/` all run the gate (with redacted secret pre-scanning of any unscanned regular `.allium` files under `docs/specs/`), while unrelated commits exit 0 immediately.
- **No vendored Allium agent skills:** Do not vendor upstream or third-party Allium agent skills into this repository.

## Consequences

- Specification drift, warnings (including empty `external entity X {}` placeholders), and `analyse` findings fail locally on commit, in `just spec-gate`, in `just check`, and in CI with inline GitHub Actions annotations and zero extra workflow logic.
- Specifications must avoid empty unreferenced `external entity X {}` placeholders until upstream changes that diagnostic or a governing specification is imported.
- Because `fail_on` and the expected `alliumpy` versions live in one file (`docs/specs/spec-gate.toml`), the CLI gate and pytest suite cannot drift apart, and any dependency update that changes either `alliumpy` or its wrapped `ALLIUM_VERSION` fails tests until the record is updated in the same change (`renovate.json` groups `alliumpy` across `pyproject.toml` and `docs/specs/spec-gate.toml` so Renovate moves the pin and recorded versions together; see [0009](0009-vulnerability-audit-and-renovate.md)).
- While `alliumpy==3.6.1.post1` is installed in the dev environment, receiver spike 02 and any subsequent CLI choice must account for `alliumpy`'s `typer>=0.29.2,<0.30` constraint if Typer is considered.
- If a single `.allium` file triggers a parser panic in `allium-tools` `3.6.1`, `just spec-gate` exits `3` and hides the other files' reports until the crashing file is isolated (for example by running `just spec-gate <path>` on individual files) or a future `alliumpy` release isolates crashing specs.
- Revisit this record if `alliumpy` drops its Typer runtime dependency, isolates per-file panics on exit `3`, or changes upstream empty-external-entity warning behaviour.
