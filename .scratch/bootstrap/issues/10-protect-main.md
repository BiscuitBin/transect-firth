# 10: Protect `main`

**Status:** ready-for-human

**Blocked by:** 09 (CI on Linux and macOS)

**What to build:** Changes reach `main` only through a pull request with a green check.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Each step here changes GitHub settings and needs the maintainer.

- [ ] `main` requires a pull request, and requires the `check` job and only that job, run against the current `main`: a branch must be up to date before it merges
- [ ] The rules apply to administrators and maintainers too, with an empty bypass list
- [ ] Force pushes to `main` and deleting it are blocked
- [ ] Merged branches are deleted automatically
- [ ] A direct push to `main` is refused, including the maintainer's own; a pull request with a red check can't merge; and a previously green pull request is blocked once `main` moves ahead of it
