# 08: Create the GitHub repository

**Status:** done

**Blocked by:** None (can start immediately)

**What to build:** `BiscuitBin/transect-firth` exists and holds `main`, so CI, Renovate and the release workflow have somewhere to run.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Each step here changes GitHub settings and needs the maintainer.

- [x] Visibility is confirmed; public is assumed, matching the other BiscuitBin projects
- [x] The bootstrap and spike tickets are on `main`, and `main` is pushed as the default branch
- [x] The local checkout has the remote configured, and worktrees can fetch from it
- [x] The description is set, and private vulnerability reporting is on
- [x] GitHub Packages (GHCR) is available to the repository for ticket 14's image, with nothing published

## Done (2026-12-08)

- Created public with `gh repo create`; `gh repo view` reports `PUBLIC`, default branch `main`, description "MVP receiver for Transect".
- `main` pushed at `81d9e5f`, holding the bootstrap and spike tickets. `origin` is configured locally, and a secondary worktree fetched from it.
- Private vulnerability reporting: `GET repos/BiscuitBin/transect-firth/private-vulnerability-reporting` returns `{"enabled":true}`.
- GHCR: the BiscuitBin org already publishes container packages to GHCR (`knarr`, `charts/knarr`), so it is available to the org's repositories. The org's per-member package policy flags are not readable with the maintainer's token, so ticket 14's first publish is the real proof. Nothing is published for this repo.
