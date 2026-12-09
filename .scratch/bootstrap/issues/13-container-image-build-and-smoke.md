# 13: Container image build and smoke

**Status:** ready-for-agent

**Blocked by:** 04 (Coverage floor and wheel smoke test), 09 (CI on Linux and macOS), 11 (Vulnerability audit and Renovate config)

**What to build:** The receiver is deployed as a container image. A contributor runs `just image` to build it from the wheel and `just image-smoke` to prove it runs, and CI does the same on every pull request. Nothing is published: ticket 14 owns the release.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No receiver behaviour yet: nothing takes, stores, confirms or refuses a file. Pushing, opening pull requests, changing GitHub settings and pushing an image each need the maintainer's authorization.

- [ ] The image builds from a `wolfi-base` base pinned by digest, with a `# tag` comment beside the digest. Every image the build uses, including a builder stage, is pinned the same way
- [ ] The build is multi-stage. A builder stage installs ticket 04's wheel, with its locked runtime dependencies (`uv export --frozen --no-dev`), into a virtual environment. The final stage holds that environment and a Python interpreter, and no source tree, tests, tickets or build tools
- [ ] The image's Python is the newest version CI tests (3.15) if Wolfi packages it; otherwise 3.14. The decision record says which, and why
- [ ] The final stage runs as a non-root user, and its entry point is `transect-firth`
- [ ] It builds for `linux/amd64` and `linux/arm64`
- [ ] `just image` builds it and `just image-smoke` runs `transect-firth --version` in it and checks the version matches the package's. Both stay outside `just check`, which stays offline
- [ ] A CI job builds and smokes the image on both platforms, natively where the runners allow, and is in the `check` job's `needs`, so a broken image blocks a merge. It uses ticket 09's composite setup, pinned actions and read-only token, and pushes nothing
- [ ] A hadolint hook joins `.pre-commit-config.yaml`. It is pinned to a commit SHA with a `# vX.Y.Z` comment, and needs neither Docker nor the network once `just initialize` has run
- [ ] The base image digest is added to the Renovate config, under the same approval and schedule
- [ ] The source distribution's allowlist (ticket 04) still leaves the container build files out
- [ ] A decision record covers the base image, the Python in it, the non-root user, and why the image is built from the wheel rather than the source tree. If the decisions folder doesn't exist yet (ticket 03 owns its index), create it with the short Status, Context, Decision, Consequences format

## Before hand-back

- [ ] Rebase onto the current `main`. Resolve conflicts in shared files (`uv.lock`, `Justfile`, `ruff.toml`, `scripts/ruff.toml`, `tach.toml`, the hook configs, the check sequence) by keeping every gate already on `main`, then re-run `just check`
- [ ] Request two adversarial reviews of the branch against `main`: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Fix or rebut each finding, and list each with its verdict and its reviewer. Ask the reviewers what the image holds beyond what it needs
- [ ] The hand-back shows hadolint failing on a deliberate Dockerfile violation, and the smoke failing on an image whose version doesn't match, then both passing
