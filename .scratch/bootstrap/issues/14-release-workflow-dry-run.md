# 14: Release workflow, dry run

**Status:** done

**Blocked by:** 03 (Agent and contributor guide, terminology, decision records), 08 (Create the GitHub repository), 13 (Container image build and smoke)

**What to build:** A maintainer can trigger the release pipeline and watch it check, build and smoke every artefact a real release would publish, without anything being published. The release targets are an assumption the maintainer can overturn: the image goes to GHCR, and the wheel and source distribution are attached to the GitHub release. Nothing goes to PyPI.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No receiver behaviour yet: nothing takes, stores, confirms or refuses a file. Pushing, opening pull requests, changing GitHub settings, tagging, creating a release and pushing an image each need the maintainer's authorization. The first real release is out of scope.

- [x] The workflow runs on version tags (`v<major>.<minor>.<patch>`) and on demand. The on-demand run has a `publish` input that defaults to off, and it is always a dry run in this ticket
- [x] It runs `just check`, builds the wheel and source distribution, and builds the `linux/amd64` and `linux/arm64` image from that wheel (ticket 13). It smokes each artefact as tickets 04 and 13 do
- [x] Guards fail the run unless:
  - the tagged commit is on `main`;
  - the tag matches the package version;
  - the changelog has a non-empty section for that version;
  - the artefact count is what the build should produce.
- [x] The publish job pushes the image to GHCR, attests the provenance of the image and both distributions, and attaches the distributions to the GitHub release. It runs behind a protected environment, holds the only write permissions in the workflow (`packages`, `contents`, `id-token`, `attestations`), and cannot run in a dry run
- [x] Attestation writes to GitHub's attestation store, so a dry run skips it and lists in the run summary the subjects and digests it would attest. If the maintainer wants dry runs to attest, the hand-back says what that publishes
- [x] Every action is pinned to a commit SHA, and every job but the publish job has a read-only token
- [x] A runbook in the docs describes a release, including the maintainer-only steps that remain: creating the protected environment, and the first real release
- [x] A decision record covers the release targets: GHCR for the image, the GitHub release for the distributions, no PyPI, and why. If the decisions folder doesn't exist yet (ticket 03 owns its index), create it with the short Status, Context, Decision, Consequences format
- [x] An on-demand dry run has completed green and is linked in the hand-back, or the hand-back says authorization to run it was not given
- [x] The workflow passes actionlint, and `just check` ends green

## Before hand-back

- [x] Rebase onto the current `main`. Resolve conflicts in shared files (`uv.lock`, `Justfile`, `ruff.toml`, `scripts/ruff.toml`, `tach.toml`, the hook configs, the check sequence) by keeping every gate already on `main`, then re-run `just check`
- [x] Request two adversarial reviews of the branch against `main`: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Fix or rebut each finding, and list each with its verdict and its reviewer. Ask the reviewers for any path by which a dry run or a mistaken tag could publish, and what the workflow's permissions allow beyond what it needs
- [x] The hand-back shows each guard failing on a deliberate mismatch (a tag that doesn't match the version, a changelog without the section), then passing

## Dry run on main (2026-12-09)

After PR #12 merged, the maintainer's orchestrator dispatched `gh workflow run release.yml --ref main -f publish=false`. [Run 48465682334](https://github.com/BiscuitBin/transect-firth/actions/runs/48465682334) completed green: `verify`, `check`, `build-and-smoke` and `guards` succeeded, and `publish` was skipped. Afterwards the repository had no workflow artifacts from the run, no environments, no releases and no GHCR package.
