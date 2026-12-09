# 0001: Commit hooks, secret scanning, `taplo`, and text hygiene

## Status

Accepted

## Context

Commit hooks and `just check` run the same read-only checks offline via `prek` (`0.6.1`) once `just initialize` has prepared the worktree. Five constraints shaped the setup:

1. **Secret scanner redaction and execution order:** Upstream `sirwart/ripsecrets` prints matched lines or the secret itself with no redaction option. In addition, `gitleaks dir` (`v8.30.1`) honours a path scope only when passed a single path; given multiple paths it scans the whole directory including gitignored and unstaged files. Finally, source-printing linters (`ruff`, `mypy`, `typos`) echo raw secrets if they run before or after a failed secret check.
2. **Offline `taplo` pinning and schema isolation:** `taplo` is available as an exact-pinned PyPI wheel (`taplo==0.9.3`) or as a GitHub-only `0.10.0` CLI release. Direct verification against `taplo 0.9.3` (matching upstream `0.10.0`) shows that `taplo lint --no-schema` still runs document-schema discovery (`#:schema` and `$schema`), attempting network fetches and failing offline.
3. **Verified offline `lychee` provisioning:** Upstream `lycheeverse/lychee`'s pre-commit wrapper falls back to downloading an unpinned `cargo-binstall` script via `curl | bash` when `lychee-<version>` is absent from `prek`'s cache. Hook preparation and offline checks must neither pass GitHub tokens to hook build scripts nor execute unverified `curl | bash` installers.
4. **Report vs. repair separation:** Commit hooks and `just check` must never mutate the worktree; automatic repairs must run only when explicitly invoked via `just format` or `just fix`.
5. **Multi-worktree hook sharing:** Git shares hooks in the common git directory across all worktrees, including sibling worktrees on branches that predate `.pre-commit-config.yaml`. `prek install --scope repo` registers `[hook "prek-managed-pre-commit"]` in `.git/config` on Git `>= 2.54` and writes a `.git/hooks/pre-commit` shim on Git `< 2.54`. Default `prek install` embeds the installing worktree's `.venv`, breaking other worktrees when that worktree is deleted, and `--force` can clobber user-installed hooks.

## Decision

- **Use `gitleaks` (`v8.30.1`) instead of `ripsecrets`, and scan secrets first with fail-fast:** `.pre-commit-config.yaml` sets `fail_fast: true` and runs `gitleaks` first (calling `gitleaks dir --redact` once per file passed by `prek`), followed by builtin `detect-private-key`, before `py-lint`, `py-typecheck`, `typos`, or any other source-printing hook. In `Justfile`, `just secret-scan` runs first in `just check` over all tracked, staged, and non-ignored untracked files via `scripts/secret_scan.py`, stopping immediately on any detection.
- **Pin the PyPI `taplo==0.9.3` wheel and isolate `taplo lint` with an empty local schema:** Pinning `taplo==0.9.3` in `[dependency-groups] dev` lets `uv sync --locked` provision `taplo` offline across Linux and macOS without a separate GitHub release downloader (to be reflected in the toolchain decision record when ticket 03 adds it). Because `--no-schema` still fetches document schemas, `just toml-check` runs `scripts/check_toml.py`, which runs `taplo format --check` followed by `taplo lint --schema <file-uri-to-empty-json>`. `--schema` overrides `#:schema`, `$schema`, and builtin schemas completely offline while keeping `taplo.toml` verbatim and preserving syntax and duplicate-key checks.
- **Provision and verify `lychee` (`0.24.2`) by pinned SHA-256 digest:** `scripts/install_hooks.py` strips `GITHUB_TOKEN`, `GH_TOKEN`, foreign `VIRTUAL_ENV` / `UV_*`, and `GIT_*` overrides from hook setup subprocesses, prepares all hook environments before installing the Git hook, downloads the pinned `lychee-v0.24.2` tarball over HTTPS without credentials or ambient proxies, verifies both archive and extracted binary SHA-256 digests, and installs `lychee-0.24.2` atomically. A local `verify-lychee` hook checks that exact SHA-256 before `lychee` runs, failing closed if the binary is missing or altered.
- **Separate report-only and repair-only configs:** `.pre-commit-config.yaml` only reports; `.pre-commit-fix.yaml` holds `end-of-file-fixer`, `mixed-line-ending --fix=lf`, `trailing-whitespace --markdown-linebreak-ext=md`, and `markdownlint-cli2 --fix`, is never installed as a Git hook, and runs twice via `just fix` after `just format` and `taplo format`.
- **Install worktree-safe shared hooks without clobbering foreign hooks:** `scripts/install_hooks.py` refuses to override `core.hooksPath`, foreign `.git/hooks/pre-commit` scripts, or foreign Git `hook.*.event` entries, verifies whichever shared hook mode `prek` installed (`config` on Git `>= 2.54` or `shim` on Git `< 2.54`), and sets a worktree-independent hook command (`env -u VIRTUAL_ENV -u UV_PROJECT_ENVIRONMENT ... UV_OFFLINE=1 uv run --frozen --offline --no-sync prek`) that passes through only when neither the working tree, `HEAD`, nor the index contains `.pre-commit-config.yaml`, and fails closed if `.pre-commit-config.yaml` is deleted from the working tree while present in `HEAD` or the index.

## Consequences

- Staged or untracked secrets are blocked with redacted output before `ruff`, `mypy`, or `typos` can echo source lines, while gitignored files (such as `.env`) are not scanned.
- `uv sync --locked` provisions both `prek==0.6.1` and `taplo==0.9.3` offline; revisit the `taplo` pin if `0.10.0+` is published to PyPI or needed for a specific feature.
- TOML files carrying `#:schema` or `$schema` URLs check offline without editing `taplo.toml`.
- Hook preparation and offline checks never execute unpinned `curl | bash` scripts or pass GitHub tokens to hook build tools.
- Primary and secondary worktrees share the hook cleanly, deleting any initialized worktree leaves commits working in remaining worktrees, and pre-hook branches commit normally while working-tree deletions of `.pre-commit-config.yaml` fail closed.
- Updating third-party hook pins requires updating the 40-character commit SHA and `# vX.Y.Z` comment (plus `LYCHEE_VERSION` and the pinned `lychee` archive/binary SHA-256 digests in `scripts/install_hooks.py`) and re-running `just initialize`.
