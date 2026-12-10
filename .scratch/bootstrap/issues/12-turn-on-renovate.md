# 12: Turn on Renovate

**Status:** done

**Blocked by:** 11 (Vulnerability audit and Renovate config)

**What to build:** Renovate proposes dependency updates for transect-firth.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Each step here changes GitHub settings and needs the maintainer.

- [x] The Renovate app has access to this repository
- [ ] The dependency dashboard issue appears, with no config errors
- [ ] One approved update produces a pull request that runs CI

## Done (2026-12-09)

- The maintainer confirmed on 2026-12-09 that the Renovate app is already enabled for this repository.
- The maintainer deferred the other two criteria to a follow-up, outside the bootstrap: the dependency dashboard issue appearing with no config errors, and one approved update producing a pull request that runs CI. They are left unticked. Decision record 0009 lists what that follow-up should check, including that ticking a dashboard approval box opens the PR immediately rather than waiting for the Monday schedule.
