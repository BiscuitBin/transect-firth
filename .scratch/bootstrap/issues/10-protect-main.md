# 10: Protect `main`

**Status:** done

**Blocked by:** 09 (CI on Linux and macOS)

**What to build:** Changes reach `main` only through a pull request with a green check.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Each step here changes GitHub settings and needs the maintainer.

- [x] `main` requires a pull request, and requires the `check` job and only that job, run against the current `main`: a branch must be up to date before it merges
- [x] The rules apply to administrators and maintainers too, with an empty bypass list
- [x] Force pushes to `main` and deleting it are blocked
- [x] Merged branches are deleted automatically
- [x] A direct push to `main` is refused, including the maintainer's own; a pull request with a red check can't merge; and a previously green pull request is blocked once `main` moves ahead of it

## Done (2026-12-09)

Applied as the repository ruleset `protect-main` (id 29142761) through the GitHub API, not as classic branch protection, because a ruleset has an explicit bypass list.

- Target: the default branch. Enforcement: active. Bypass list: empty; the API reports `current_user_can_bypass: never` for the maintainer's own account.
- Rules: `pull_request` (0 required approvals), `required_status_checks` with only `check` from GitHub Actions (app 15368) and `strict_required_status_checks_policy: true`, `non_fast_forward`, `deletion`.
- `delete_branch_on_merge` is on. The `ticket/03-docs` branch was deleted automatically when PR #2 merged.

Proven live:

- A direct push to `main` from the maintainer's account was refused: "Changes must be made through a pull request" and "Required status check "check" is expected".
- A red check blocks a merge: throwaway PR #6 (`probe/red-check`, an unused import) failed `check`, showed `BLOCKED`, and `gh pr merge` was refused because "the base branch policy prohibits the merge". The PR was closed and its branch deleted.
- A previously green pull request is blocked once `main` moves: PR #5 had a green `check` at `2461715`, became `BEHIND` when PR #2 merged, and its merge was refused until it was rebased.

Not attempted live: a force push to `main` and deleting `main`. Both are shown only by the effective rules for `main` (`GET repos/BiscuitBin/transect-firth/rules/branches/main`), which list `non_fast_forward` and `deletion` from this ruleset.

Required approvals stay at 0: pull requests here carry the maintainer's own identity, and with no bypass the maintainer could not approve them.
