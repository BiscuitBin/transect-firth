# 06: Allium spec gate on alliumpy 3.6.1.post1

**Status:** ready-for-agent

**Blocked by:** 01 (Installable receiver package behind one green check), 05 (Commit hooks and text hygiene)

**What to build:** The receiver's behaviour is specified in Allium before it is built, and `just check` verifies the specs. The checker is alliumpy (`BiscuitBin/alliumpy`, PyPI `alliumpy`) at its latest release, `3.6.1.post1` (tag `v3.6.1.post1`, commit `6c73109`). The project uses every feature that release added (its CHANGELOG and decision 0019):

- the `alliumpy gate` command, which runs check and analyse together;
- its `--fail-on error|warning|info`, `--fail-on-findings` and `--format github|text` options;
- the in-process Python API, `alliumpy.check` and `alliumpy.analyse`, which return `Report`, `FileReport` and `Finding` values and raise `AlliumError`.

It also uses what 3.6.1 already had: `parse`, `Diagnostic` and `ALLIUM_VERSION`.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No receiver behaviour yet, in the code or in the spec. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

Checked 2026-12-08; re-verify at pickup:

- Against PyPI and the `3.6.1.post1` wheel, run:
  - 3.6.1.post1 is the newest release on PyPI;
  - `alliumpy.ALLIUM_VERSION` is `"3.6.1"`, the upstream Allium version the wheel wraps, while `importlib.metadata.version("alliumpy")` is `"3.6.1.post1"`;
  - the package exports `ALLIUM_VERSION`, `AlliumError`, `Diagnostic`, `FileReport`, `Finding`, `Report`, `analyse`, `check`, `parse` and `version`;
  - `alliumpy gate` on an empty folder prints "No .allium files found." and exits 2.
- Read in alliumpy's CHANGELOG and decision 0019 (`docs/decisions/0019-alliumpy-gate-script.md` at tag `v3.6.1.post1`), not run:
  - the post release repackaged the wheel and kept the crates at 3.6.1, and `alliumpy==3.6.1` does not select `3.6.1.post1`;
  - the gate's exit statuses: 0 pass; 1 fail, which includes an unreadable file and a directory it cannot search; 2 a usage error or no `.allium` file found; 3 the checker panicked or printed something other than its reports;
  - the wheel depends on `typer>=0.29.2,<0.30`, which brings pydantic, rich and others into the development environment;
  - upstream's checker warns on an empty `external entity X {}` placeholder that no rule names, so such a placeholder fails a gate run with `--fail-on warning`.

## Acceptance

- [ ] Check at pickup for an alliumpy release newer than `3.6.1.post1`. If there is one, use it and every feature it adds, and say so in the hand-back
- [ ] alliumpy is an exact-pinned development dependency, `==3.6.1.post1` (with the `.postN` suffix), not a runtime one
- [ ] One root spec under `docs/specs/` describes only the existing version entry point. It has no receiver behaviour, and copies nothing from transect's specs
- [ ] `just spec-gate` runs `alliumpy gate` offline over `docs/specs/`
  - It passes `--fail-on warning` explicitly, so the policy is visible rather than left to the default.
  - It also passes `--fail-on-findings`.
  - When `GITHUB_ACTIONS` is set, it passes `--format github`, so CI gets inline annotations with no logic of its own; otherwise `--format text`.
  - It accepts optional paths, and it runs on its own and as part of `just check`.
- [ ] The recipe passes the gate's exit status through unmasked. Controls prove it:
  - 2 on a folder with no spec;
  - 1 on a throwaway copy holding an unreadable spec file, and on one holding a directory that cannot be searched;
  - 3 only if an input that panics the checker can be found. If none can, the hand-back says so, and shows from the recipe's code that it passes any status through.
- [ ] A pytest test calls `alliumpy.check` and `alliumpy.analyse` on the specs, in process. alliumpy reports an empty input or an unreadable file through the report's status and stderr, not as a `FileReport`, so the test checks those first:
  - the set of files in each report equals the expected, non-empty set of spec files found on disk;
  - each report's status is 0 and its stderr is empty;
  - it applies the same policy as the gate: no diagnostic at or above the shared severity threshold (`warning`) in any `FileReport`, and no `Finding`. Info-level diagnostics pass both. The threshold is written once and read by both the recipe and the test, so they can't drift apart;
  - an `AlliumError` fails the test;
  - controls prove the test fails on an empty spec folder and on an unreadable spec, as the gate does.
- [ ] A test asserts `alliumpy.ALLIUM_VERSION == "3.6.1"` and the installed distribution version `== "3.6.1.post1"`, both read from one place that records them, so a Renovate bump that changes either fails until that record is updated. If ticket 11's Renovate config exists, it moves the pin and the record in one update
- [ ] A local prek hook runs `just spec-gate` when a `.allium` file changes, with `pass_filenames: false`, and the hand-back shows it firing on a commit
- [ ] A decision record says what specs decide, and that a user-visible change updates the spec first. It also records:
  - the shared threshold, and why both `--fail-on warning` and `--fail-on-findings` are on;
  - that alliumpy's Typer range, `>=0.29.2,<0.30`, constrains any Typer version the receiver adopts while alliumpy is installed (spike 02 chooses the CLI framework);
  - that an empty `external entity X {}` placeholder raises a warning, so it fails this gate;
  - that if one spec crashes the checker, the gate exits 3 and hides the other files' results.
- [ ] If the decisions folder doesn't exist yet (ticket 03 owns its index), create it with the short Status, Context, Decision, Consequences format, and add this ticket's record so 03 can index it
- [ ] No Allium agent skills are vendored

## Before hand-back

- [ ] Rebase onto the current `main`. Resolve conflicts in shared files (`uv.lock`, `Justfile`, `ruff.toml`, `scripts/ruff.toml`, `tach.toml`, the hook configs, the check sequence) by keeping every gate already on `main`, then re-run `just check`
- [ ] Request two adversarial reviews of the branch against `main`: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Fix or rebut each finding, and list each with its verdict and its reviewer
- [ ] The hand-back shows the gate failing on a spec with a warning, then on an analyse finding, then passing. It also shows the annotation output with `GITHUB_ACTIONS=true`
