# 08: Create the GitHub repository

**Status:** ready-for-human

**Blocked by:** None (can start immediately)

**What to build:** `BiscuitBin/transect-firth` exists and holds `main`, so CI, Renovate and the release workflow have somewhere to run.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Each step here changes GitHub settings and needs the maintainer.

- [ ] Visibility is confirmed; public is assumed, matching the other BiscuitBin projects
- [ ] The bootstrap and spike tickets are on `main`, and `main` is pushed as the default branch
- [ ] The local checkout has the remote configured, and worktrees can fetch from it
- [ ] The description is set, and private vulnerability reporting is on
- [ ] GitHub Packages (GHCR) is available to the repository for ticket 14's image, with nothing published
