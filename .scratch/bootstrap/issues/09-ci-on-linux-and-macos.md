# 09: CI on Linux and macOS

**Status:** ready-for-agent

**Blocked by:** 01 (Installable receiver package behind one green check), 08 (Create the GitHub repository)

**What to build:** Every pull request and every push to `main` runs the same `just check` a contributor runs.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No receiver behaviour yet: nothing takes, stores, confirms or refuses a file. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

- [ ] The full check runs on:
  - Linux x86_64 with Python 3.14 and 3.15;
  - Linux aarch64 with 3.15;
  - Apple silicon macOS with 3.15.

  The logs show the Python version used. The 3.14 job overrides `.python-version` through uv, not by editing the file.
- [ ] A composite setup action does all setup:
  - installs uv at a pinned version, with the cache keyed on `uv.lock`;
  - installs `rust-just` at a pinned version;
  - restores and saves the prek hook-environment cache;
  - runs `just initialize`.

  CI has no check logic of its own: each job runs `just check`.
- [ ] One job named `check` summarises the rest with `if: always()`, and fails if any of them failed, was cancelled or was skipped. Later tickets add their CI jobs to its `needs`, so `check` stays the one required job (ticket 10)
- [ ] Actions are pinned to commit SHAs, the token is read-only (`permissions: contents: read`), checkout uses `persist-credentials: false`, and no secrets are used
- [ ] A newer push cancels the older run on a pull request, but never on `main`
- [ ] When the spec gate exists (ticket 06), its findings show as GitHub annotations through `just check`, with no extra CI step

## Before hand-back

- [ ] Rebase onto the current `main`. Resolve conflicts in shared files (`uv.lock`, `Justfile`, `ruff.toml`, `scripts/ruff.toml`, `tach.toml`, the hook configs, the check sequence) by keeping every gate already on `main`, then re-run `just check`
- [ ] Request two adversarial reviews of the branch against `main`: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Fix or rebut each finding, and list each with its verdict and its reviewer
- [ ] The hand-back links a green pull request run, and one that a deliberate failure turned red
