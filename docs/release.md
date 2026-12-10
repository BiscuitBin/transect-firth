# Release runbook

This runbook describes how `transect-firth` releases are dry-run, prepared, cut, verified, and recovered.

Release targets are defined in [decision 0013](decisions/0013-release-targets.md):

- **Container image (`linux/amd64`, `linux/arm64`):** `ghcr.io/biscuitbin/transect-firth` (tagged `<version>` and `sha-<short>`; never `latest`).
- **Python distributions (wheel and source distribution):** attached to the GitHub release for `v<version>`.
- **PyPI:** nothing is published to PyPI.

Every action that mutates remote state (pushing a branch or tag, opening a pull request, creating the `release` environment, triggering a workflow run, or approving a release deployment) requires explicit maintainer authorization. Authorization for one action does not authorize the next.

## What `.github/workflows/release.yml` does

The workflow ([.github/workflows/release.yml](../.github/workflows/release.yml)) triggers on:

- **Version tag pushes:** `v<major>.<minor>.<patch>` (`push.tags: ['v[0-9]+.[0-9]+.[0-9]+']`).
- **On-demand dispatches (`workflow_dispatch`):** carries a boolean `publish` input that defaults to `false`. On-demand runs are dry-run only; passing `publish=true` fails closed immediately in `verify`, and the `publish` job's condition requires `github.event_name == 'push'` and `github.ref_type == 'tag'`.

Top-level `permissions` is `{}` (deny all). Every non-publish job sets `permissions: contents: read`, uses `persist-credentials: false`, disables Actions caches (`cache: 'false'`), and pins all external actions to 40-character commit SHAs and helper container images to `sha256` digests:

1. **`verify` (read-only):** Runs [scripts/verify_release.py](../scripts/verify_release.py) to check:
   - trigger mode (version tag push vs dry-run dispatch);
   - on any tag push (`publish` mode): the repository variable `RELEASE_PUBLISH_ENABLED` must equal `'true'` (fails closed before `publish` can be scheduled, preventing an accidental tag from auto-creating an unprotected `release` environment);
   - strict `<major>.<minor>.<patch>` package version in [pyproject.toml](../pyproject.toml) (placeholder `0.0.0` is refused on publish);
   - on any tag ref: strict `v<major>.<minor>.<patch>` tag syntax, exact match against `[project].version`, and exact binding to the checked-out commit;
   - ancestry of the commit on `origin/main` (fatal on publish or tag refs; warning in branch dry runs);
   - a single dated section `## [<version>] - YYYY-MM-DD` in [CHANGELOG.md](../CHANGELOG.md) with visible release-note content (HTML comments such as `<!-- TODO -->`, empty fenced code blocks, headings alone, and link reference definitions alone are rejected; missing section warns only on a bootstrap `0.0.0` branch dry run and fails closed for any bumped version or tag).
2. **`check` (read-only):** Checks out the exact verified commit SHA and runs `just initialize` and `just check` without Actions caches.
3. **`build-and-smoke` (read-only):** Builds the wheel and source distribution once into `${{ runner.temp }}/dist`, verifies the exact artefact count (`2`) and filenames, runs `just wheel-smoke --dist-dir` against those exact files, calls `just image --dist-dir "$DIST_DIR" --platform linux/amd64,linux/arm64 --oci-layout ... --no-cache` (with `BUILDX_NO_DEFAULT_ATTESTATIONS=1`) to build a single multi-arch OCI archive from that exact wheel, verifies the OCI image layout covers exactly `linux/amd64` and `linux/arm64` with valid blob digests and baseline CPU variants, and exports each verified platform from that archive to `docker load` to run `just image-smoke` for both `linux/amd64` and `linux/arm64` without rebuilding. On dry runs nothing is uploaded to GitHub Actions; `dist` and `oci-image` artifacts are uploaded only when `verify` authorizes a publish run (`publish == 'true'`).
4. **`guards` (read-only):** Re-checks the combined artefact counts (`2` Python distributions + `2` container image platforms in `1` multi-arch OCI index) and digests. On a dry run, writes the attestation subjects and SHA-256 digests to the workflow run summary (`$GITHUB_STEP_SUMMARY`) and skips attestation.
5. **`publish` (`environment: release`, write scopes only here):** Runs only when every upstream job succeeded (`success()`), the repository is `BiscuitBin/transect-firth` (never runs on forks), `vars.RELEASE_PUBLISH_ENABLED == 'true'`, the event is a `push` of a `refs/tags/v*` tag, and both `verify` and `guards` output `publish=true`. It holds `packages: write`, `contents: write`, `id-token: write`, and `attestations: write`, checks out no repository code, and:
   - re-checks via the GitHub API that `refs/tags/<tag>` still resolves to the exact commit verified before approval;
   - downloads `dist`, `oci-image`, and `release-notes` and re-verifies every SHA-256 digest and file count;
   - probes GHCR (`ghcr.io/biscuitbin/transect-firth:<version>` and `sha-<short>`) with a masked read-only (`:pull`) bearer token and probes GitHub Releases (`tags/<tag>` plus any draft release targeting `<tag>`), failing closed unless all are absent (never overwrites an existing release or tag);
   - logs in to GHCR, re-verifies `refs/tags/<tag>` against the verified commit immediately before the first external write, pushes the exact smoked multi-arch OCI layout via digest-pinned `crane`, asserts the pushed index digest matches the verified digest, and tags `sha-<short>`;
   - attests build provenance for the container image (`actions/attest-build-provenance` with `push-to-registry: true` and `create-storage-record: false`, avoiding `artifact-metadata: write`), immediately logs out of GHCR and deletes `~/.docker/config.json`, then attests both Python distributions (`subject-path: 'dist/*'`);
   - re-checks `refs/tags/<tag>` against the verified commit immediately before `gh release create --verify-tag` (closing the TOCTOU window across image push and attestation), then creates the GitHub release using the validated changelog notes and attaching the wheel and source distribution.

### Why dry runs skip attestation

Calling `actions/attest-build-provenance` on a public repository writes signed SLSA Build Provenance v1 bundles to GitHub's public artifact attestation store (`https://github.com/BiscuitBin/transect-firth/attestations`) and publishes permanent, append-only entries to the public Sigstore Rekor transparency log. With `push-to-registry: true`, it also attempts to push OCI referrer artefacts to GHCR. Enabling dry-run attestation would therefore publish public, permanent records and require granting `id-token: write` and `attestations: write` to dry runs. Dry runs skip attestation (and upload no Actions artifacts) and instead list the exact subjects and digests they would attest in the run summary.

## Running an on-demand dry run

GitHub requires the workflow file to exist on the default branch (`main`) before `workflow_dispatch` can run against it.

```sh
gh workflow run release.yml --ref main -f publish=false
gh run list --workflow release.yml --event workflow_dispatch --limit 5 \
  --json databaseId,status,conclusion,headSha,createdAt,url
gh run watch <run-id>
```

Expected outcome on `main` (at bootstrap version `0.0.0`):

- `verify`, `check`, `build-and-smoke`, and `guards` all finish green.
- `verify` emits a warning that `CHANGELOG.md` has no dated `[0.0.0]` section (expected for bootstrap `0.0.0` before a version is cut).
- No Actions artifacts are uploaded (`release-notes`, `dist`, and `oci-image` uploads are skipped in dry runs).
- `guards` prints the **Release dry run** summary listing the GHCR image index digest, `linux/amd64` and `linux/arm64` platform digests, and wheel and source distribution SHA-256 digests.
- `publish` is **skipped** (never enters or creates the `release` environment, never pushes to GHCR, never creates a GitHub release, and never writes attestations).

## Maintainer-only setup before the first real release

Complete **every** prerequisite below in order before pushing the first version tag:

1. **Create the protected `release` environment** in repository settings (`Settings -> Environments -> New environment`, named `release`):
   - Enable **Required reviewers** and add the maintainer. Leave **Prevent self-review** unchecked if a single maintainer approves their own tag.
   - Restrict **Deployment branches and tags** to selected branches and tags matching `v*.*.*` (tags only; do not allow arbitrary branches).
2. **Create a tag protection ruleset for `v*` (required prerequisite):**
   - Matching `protect-main` from ticket 10, create an active repository tag ruleset targeting `refs/tags/v*` that blocks force updates and deletions of version tags. This is a mandatory prerequisite before enabling publishing so a tag cannot be moved or deleted while waiting for environment approval or during `publish`.
3. **Verify repository visibility, protected `release` environment, and `v*` tag ruleset (pre-flight):**

   ```sh
   gh api repos/BiscuitBin/transect-firth --jq '{visibility, default_branch}'
   gh api repos/BiscuitBin/transect-firth/environments/release \
     --jq '{protection_rules, deployment_branch_policy}'
   gh api repos/BiscuitBin/transect-firth/rulesets --jq '.[] | {name, target, enforcement}'
   ```

   Confirm `visibility` is `public` (required reviewers and artifact attestations require a public repository on non-Enterprise plans), `protection_rules` includes `required_reviewers`, `deployment_branch_policy` allows only version tags, and an active `tag` ruleset protects `refs/tags/v*`.
4. **Enable tag publishing via repository variable `RELEASE_PUBLISH_ENABLED` (last step only):**
   - Only **after** steps 1–3 are verified active, set Actions repository variable `RELEASE_PUBLISH_ENABLED` to `true` (`Settings -> Secrets and variables -> Actions -> Variables -> New repository variable`).
   - While `RELEASE_PUBLISH_ENABLED` is unset (the default) or not `'true'`, any version tag push fails closed in `verify` and `publish` is never scheduled, preventing GitHub from auto-creating an unprotected `release` environment.

## Cutting the first real release (and subsequent releases)

1. **Prepare the release pull request (local + PR to `main`):**
   - Create a branch from up-to-date `main`, e.g. `git switch -c release/v0.1.0 main`.
   - Bump `[project].version` in [pyproject.toml](../pyproject.toml) from `0.0.0` to the target `<major>.<minor>.<patch>` (for example `0.1.0`).
   - Run `just lock` (or `uv lock`) so [uv.lock](../uv.lock) records the new package version cleanly, then `just sync`.
   - In [CHANGELOG.md](../CHANGELOG.md), move the entries under `## [Unreleased]` into a new dated section `## [0.1.0] - YYYY-MM-DD` (UTC date) with visible release-note content, leaving `## [Unreleased]` ready for future work.
   - Run `just check` and verify it passes with no worktree changes.
   - Push the branch, open a pull request to `main`, wait for the required `check` job to pass, and merge.
2. **Run pre-flight checks (read-only):**
   - Run the `gh api` commands in **Maintainer-only setup** above to confirm the protected `release` environment, active `v*` tag ruleset, and `RELEASE_PUBLISH_ENABLED=true` variable are all in place.
   - Optionally run an on-demand dry run on `main` (`gh workflow run release.yml --ref main -f publish=false`) to verify the release commit end-to-end before tagging.
3. **Tag the merged release commit on `main` and push the tag:**

   ```sh
   git fetch origin
   git checkout origin/main
   git tag -a v0.1.0 -m "transect-firth v0.1.0"
   git push origin v0.1.0
   ```

4. **Monitor guards and approve deployment:**
   - Watch the `Release` workflow triggered by `v0.1.0`.
   - Confirm `verify`, `check`, `build-and-smoke`, and `guards` all finish green.
   - Review the pending deployment for the `release` environment and approve it.
5. **First release only — set GHCR package visibility to Public:**
   - On the very first push to GHCR, GitHub creates the container package `ghcr.io/biscuitbin/transect-firth` as **Private** by default (a linked package inherits repository access permissions, not public visibility).
   - In GitHub (`BiscuitBin -> Packages -> transect-firth -> Package settings`), confirm the package is linked to `BiscuitBin/transect-firth`, then set **Change package visibility** to **Public** so users can pull without authentication. (Changing a GHCR package to Public is one-way and only needed once.)
6. **Verify published artefacts and provenance:**

   ```sh
   gh release view v0.1.0 --repo BiscuitBin/transect-firth
   gh attestation verify "oci://ghcr.io/biscuitbin/transect-firth@<image-digest>" \
     --repo BiscuitBin/transect-firth
   gh release download v0.1.0 --repo BiscuitBin/transect-firth --dir ai_tmp/verify-v0.1.0
   gh attestation verify "ai_tmp/verify-v0.1.0/transect_firth-0.1.0-py3-none-any.whl" \
     --repo BiscuitBin/transect-firth
   gh attestation verify "ai_tmp/verify-v0.1.0/transect_firth-0.1.0.tar.gz" \
     --repo BiscuitBin/transect-firth
   ```

## Failure recovery

- **Failure before `publish` starts (or before GHCR push):** Nothing was published. Fix the issue on `main` (if needed), and cut a new patch version if the tag is already protected, or re-run if it was a transient runner failure before the tag moved.
- **Failure after the GHCR image push (for example during attestation or GitHub release creation):** A re-run of `publish` will stop at the GHCR existence guard because `ghcr.io/biscuitbin/transect-firth:<version>` already exists. Never overwrite an existing published tag or push artefacts manually out-of-band; bump the patch version (for example `0.1.1`) and cut a clean release so the image, GitHub release, and all attestations belong to one verified run.
