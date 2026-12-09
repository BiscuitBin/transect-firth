# 05: Commit hooks and text hygiene

**Status:** ready-for-agent

**Blocked by:** 01 (Installable receiver package behind one green check)

**What to build:** Committing runs fast checks on the change, and `just check` runs the same checks across the whole repo, so problems surface before CI. The setup follows pachinko_client's ticket 05, as worked in commit `39daebf` (not yet on pachinko_client's `main`), which follows smolquint. Ticket 13 adds a Dockerfile linter to these hooks.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No receiver behaviour yet: nothing takes, stores, confirms or refuses a file. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

## Hooks

- [ ] prek runs the hooks. It is an exact-pinned dev dependency (0.6.1 checked 2026-12-08, re-verify at pickup), and every third-party hook is pinned to a 40-character commit SHA with a `# vX.Y.Z` comment
- [ ] There are two configs:
  - `.pre-commit-config.yaml` only reports.
  - `.pre-commit-fix.yaml` holds the repairs. It is never installed as a hook and runs only through `just fix`, twice, after `just format`. Its repairs are end-of-file-fixer, mixed-line-ending `--fix=lf`, trailing-whitespace `--markdown-linebreak-ext=md`, and markdownlint-cli2 `--fix`. `just fix` also runs `taplo format`.
- [ ] The report-only config sets `fail_fast: true` and runs gitleaks first, so a hook that prints source (ruff, mypy, typos) never runs on a staged secret. pachinko_client's worked ticket added this
- [ ] The report-only config excludes `.git/`, `.venv/`, `ai_tmp/`, `build/`, `dist/` and `uv.lock`. It runs:
  - gitleaks through `gitleaks dir --redact`, called once per file prek passes, failing if any call fails. pachinko_client found that gitleaks 8.30.1 honours a path only when given exactly one, and with several scans the whole directory, ignored and unstaged files included; not re-checked here;
  - local `py-lint` and `py-typecheck` hooks that call `just`, with `pass_filenames: false`, limited to Python files, `ruff.toml`, `scripts/ruff.toml` and `mypy.ini`;
  - builtins: check-added-large-files `--maxkb=768 --enforce-all`, check-case-conflict, check-executables-have-shebangs, check-json, check-jsonc, check-merge-conflict `--assume-in-merge`, check-shebang-scripts-are-executable, check-toml, check-yaml, detect-private-key;
  - editorconfig-checker from its own repository (not the npm wrapper), limited to `types: [text]`;
  - markdownlint-cli2;
  - typos with `args: [--force-exclude]`, which overrides upstream's `--write-changes` so it only reports;
  - lychee, offline, with `LYCHEE_VERSION=<version>` as the first argument, matching the rev comment. pachinko_client found that without it the hook runs `git describe` against this repo at commit time and fails; not re-checked here. A local hook before it verifies the prepared lychee binary, so a missing one fails closed instead of falling back to a download;
  - shellcheck (shellcheck-py);
  - actionlint, limited to `^\.github/workflows/.*\.ya?ml$`;
  - taplo, through a local `toml-check` hook that calls `just toml-check` with `pass_filenames: false`. The recipe runs `taplo format --check` and `taplo lint --no-schema` over every TOML file the config includes. `--no-schema` stops a schema directive in a TOML file from fetching anything.
- [ ] A decision record explains why gitleaks and not ripsecrets: upstream ripsecrets prints the secret it found and has no redaction option. If gitleaks can't redact either, choose another scanner and record why
- [ ] If the decisions folder doesn't exist yet (ticket 03 owns its index), create it with the short Status, Context, Decision, Consequences format, and add this ticket's record so 03 can index it
- [ ] taplo is pinned and available offline after `just initialize`. Choose between the PyPI `taplo` wheel and the newest CLI release on GitHub, pin it, and say which in the toolchain decision record
- [ ] `just lint` runs prek over all files and is part of `just check`
- [ ] `just initialize` prepares every hook environment (including lychee's), so `just check` stays offline
- [ ] Commits from the primary checkout and from a secondary worktree both run the hooks, and deleting a worktree doesn't break commits elsewhere. smolquint's hook installer sets `--hook-command "env -u VIRTUAL_ENV uv run --frozen --offline --no-sync prek"`
- [ ] The existing tickets pass the text hooks

## Text-tool configs (state these exactly)

`.editorconfig`, with a reason comment above each exception:

- `root = true`
- `[*]`: `charset = utf-8`, `end_of_line = lf`, `indent_style = space`, `indent_size = 2`, `insert_final_newline = true`, `trim_trailing_whitespace = true`
- `[Justfile]` and `[*.{py,pyi}]`: `indent_size = 4`
- `[Makefile]`: `indent_style = tab`, `indent_size = unset`
- `[LICENSE]` (the canonical Apache-2.0 text has its own indentation) and `[*.allium]` (specs use their own layout): `indent_size = unset`
- `[*.md]` (list continuations, fenced blocks and hard line breaks vary): `indent_size = unset`, `trim_trailing_whitespace = false`

`.markdownlint-cli2.jsonc`. Keep the reason comments. Omit `"globs"` so only the files prek passes are checked:

```jsonc
{
  "config": {
    "default": true,
    "MD013": false,                              // Prose is not wrapped to a column width.
    "MD024": { "siblings_only": true },          // Repeated subheadings under different parents.
    "MD025": { "front_matter_title": "" },       // Frontmatter title plus a level-one body heading.
    "MD033": { "allowed_elements": ["br", "important"] }, // AGENTS.md may use <important if> blocks.
    "MD041": false                               // The first line need not be a level-one heading.
  },
  "ignores": [".venv", "ai_tmp", "dist", "build"]
}
```

`_typos.toml`:

```toml
[files]
extend-exclude = [".venv/", "ai_tmp/", "build/", "dist/", "uv.lock"]
```

`lychee.toml`. Caching is off so offline runs never write a cache into the worktree:

```toml
cache = false
max_retries = 2
max_concurrency = 8
timeout = 20
accept = [200, 204, 206, 429]
exclude_path = [".git", ".venv", "ai_tmp", "build", "dist"]
```

`taplo.toml`, adapted from alliumpy, with the width matched to ruff:

```toml
# Every TOML file in the repo; uv.lock is not *.toml, and is checked by `just lock-check`.
include = ["**/*.toml"]
# Environments, build output and scratch files have other owners; fixtures are input data.
exclude = [".venv/**", "ai_tmp/**", "build/**", "dist/**", "tests/fixtures/**"]

[formatting]
# Match ruff's line length and use compact two-space nesting.
column_width = 99
indent_string = "  "
# Stable small diffs: no padding churn, and keep explanatory key and array order.
align_entries = false
reorder_keys = false
reorder_arrays = false
```

- [ ] The configs above are in place. Any word added to typos, and any extra exclude, carries a reason comment
- [ ] Checked 2026-12-08: typos reports real identifiers in these tickets: ruff's flake8-copyright prefix and its rule code, and `spawnve`, an `os` function in ticket 02's ban table. Allowing `CPY`, `CPY001` and `spawnve` under `[default.extend-identifiers]` clears them; each needs its reason comment, as in pachinko_client's worked `_typos.toml`. Add any others the code brings the same way
- [ ] `ruff.toml` and `scripts/ruff.toml` pass `taplo format --check`. If taplo moves the aligned reason comments in ticket 01's `ignore` and `per-file-ignores` arrays, keep taplo's layout and the comments' words

## Before hand-back

- [ ] Rebase onto the current `main`. Resolve conflicts in shared files (`uv.lock`, `Justfile`, `ruff.toml`, `scripts/ruff.toml`, `tach.toml`, the hook configs, the check sequence) by keeping every gate already on `main`, then re-run `just check`
- [ ] Request two adversarial reviews of the branch against `main`: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Fix or rebut each finding, and list each with its verdict and its reviewer
- [ ] The hand-back shows a commit blocked by a lint error, one blocked by a fake secret with the secret not printed (with several files staged and an ignored file holding another fake secret that must not be reported), and one blocked by a badly formatted TOML file
