# 0013: Release targets (GHCR, GitHub release, no PyPI)

## Status

Accepted

## Context

`transect-firth` is an MVP HTTP receiver service (a first collector for Transect) deployed primarily as a multi-architecture (`linux/amd64`, `linux/arm64`) container image. While the package itself is built as a standard Python wheel and source distribution (and the container image installs that exact wheel), `transect-firth` is a deployable network service rather than a general-purpose Python library for downstream `pip install` users. Publishing to PyPI would add a third external registry, a PyPI Trusted Publisher lifecycle, and name-squatting/support expectations for a service that operators deploy via container image digests or pinned release artefacts.

At the same time, operators, auditors, and contributors still benefit from downloadable, provenance-attested Python distributions (wheel and source distribution) attached to each tagged GitHub release alongside the changelog notes.

## Decision

- **Container image to GHCR:** Publish the multi-architecture (`linux/amd64` and `linux/arm64`) OCI container image to GitHub Container Registry at `ghcr.io/biscuitbin/transect-firth`, tagged with `<version>` and `sha-<short>` (never a mutable `latest` tag), with build provenance attested via `actions/attest-build-provenance` (`push-to-registry: true`, `create-storage-record: false`).
- **Python distributions to the GitHub release:** Attach the smoke-tested wheel (`transect_firth-<version>-py3-none-any.whl`) and source distribution (`transect_firth-<version>.tar.gz`) to the corresponding tagged GitHub release (`v<version>`), with build provenance attested via `actions/attest-build-provenance` (`subject-path: 'dist/*'`).
- **No PyPI publication:** Do not publish `transect-firth` to PyPI or TestPyPI, and keep PyPI credentials and Trusted Publishing out of `.github/workflows/release.yml`.
- **Single-target provenance and least privilege:** Keep all checks, builds, smokes, and guards in read-only jobs (`contents: read`), and restrict all write permissions (`packages: write`, `contents: write`, `id-token: write`, `attestations: write`) to the `publish` job behind the protected `release` environment, which never runs in a dry run.

## Consequences

- Every release uses GitHub's native identity (`github.token` and OIDC) with zero long-lived registry tokens or external PyPI account configuration.
- Operators deploy the receiver by pulling a pinned GHCR digest (`ghcr.io/biscuitbin/transect-firth@sha256:...`) and can verify the provenance of the image, wheel, and source distribution uniformly with `gh attestation verify`.
- Users cannot run `pip install transect-firth` or `uvx transect-firth` from PyPI; anyone installing the Python package outside the container downloads the wheel or source distribution from the GitHub release or installs from source.
- Because `create-storage-record` is disabled on the image attestation step, the `publish` job does not need `artifact-metadata: write`, keeping its scopes strictly to `packages`, `contents`, `id-token`, and `attestations`.
- Revisit this decision if `transect-firth` grows a reusable client/SDK surface or if operators ask for PyPI distribution alongside GHCR.
