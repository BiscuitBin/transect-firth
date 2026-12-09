# 01: Installable receiver package behind one green check

**Status:** ready-for-agent

**Blocked by:** None (can start immediately)

**What to build:** A contributor clones the repo, runs `just initialize`, then `just check`, and gets a green result. The project ships `transect-firth`, which will be the MVP receiver for Transect (`BiscuitBin/transect` at `7937dd9`): the HTTP service that transect's client pushes closed DuckDB database files to. It is not transect's test receiver, which lives in transect's own tests. At this stage the only behaviour is the version: `transect-firth --version`, `python -m transect_firth --version` and `transect_firth.__version__`. One async test proves the anyio test setup runs on both backends. pachinko_client (`BiscuitBin/pachinko_client` at `631d48d`) shows the project's shape, and rove (`BiscuitBin/rove` at `615d093`) holds the fullest commented configs.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No receiver behaviour yet: nothing takes, stores, confirms or refuses a file. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

## Package

- [ ] Distribution `transect-firth`, import package `transect_firth`, console script `transect-firth`. These names are an assumption the maintainer can overturn; if they have, use theirs everywhere
- [ ] Uses a src layout and ships `py.typed`. `requires-python = ">=3.14"`. The tooling interpreter (`.python-version`) is 3.15
- [ ] Carries the Apache-2.0 licence file and metadata. The copyright holder is Steven Cutting, as in pachinko_client; ask the maintainer if that is not settled
- [ ] The version is written in exactly one place. `transect-firth --version` and `python -m transect_firth --version` print it, and `transect_firth.__version__` exposes it
- [ ] The entry point uses stdlib `argparse`, in the module `transect_firth.cli`. `transect_firth/__main__.py` only calls it. No CLI framework is added: spike 02 (`.scratch/receiver-spikes/issues/02-spike-the-server-stack.md`) chooses one
- [ ] The package has no runtime dependencies. anyio is a dev dependency, used by the pytest plugin, until the first receiver behaviour needs it. A test proves that `import transect_firth` in a fresh interpreter loads nothing outside the standard library
- [ ] The build backend is hatchling, exact-pinned. Development tools are exact pins in a `dev` dependency group, at the stable version current when the ticket is picked up, and the lockfile is committed. Checked 2026-12-08, re-verify at pickup: uv 0.13.13, ruff 0.17.6, mypy 2.4.1, pytest 9.2.0, anyio 4.16.0, trio 0.35.0
- [ ] The anyio pytest plugin is active through one shared `anyio_backend` fixture in `tests/conftest.py`, parametrised over `asyncio` and `trio`. One async test runs on both backends. trio is a dev dependency only, and no file imports it (ticket 02 bans it)
- [ ] Tests start processes only through anyio's process API (`anyio.run_process`, `anyio.open_process`), never `subprocess` or `os`, so ticket 02's bans land on a green tree. The version tests run the installed console script and `python -m transect_firth` that way, on both backends

## One green check

- [ ] `just` is the task runner. Recipes run tools through `uv run --frozen`
- [ ] `just check` runs the lockfile check, ruff lint and format check, mypy strict and pytest, and stops at the first failure
- [ ] `just check` fails if any step changes the worktree, and still works when there were uncommitted changes before it started. This guard is a small repository script in `scripts/`, which is the only place that may import `subprocess` (ticket 02). pachinko_client's `scripts/check.py` and smolquint's check runner show the pattern
  - What it protects: HEAD, the index, and the content hash of every tracked file and every untracked file that isn't ignored, taken before the first step and compared after each one. Files that were already dirty are fingerprinted too, so a step that rewrites them is caught.
  - What it doesn't: generated output. Every tool that writes (coverage data, the wheel build and smoke environment, caches) writes into its own named, gitignored location, listed in one place in `.gitignore` with a comment per entry. Writing anywhere else is a failure.
- [ ] `just format` applies automatic fixes; no check does
- [ ] After `just initialize`, `just check` passes with no network. The hand-back proves it with outside network access actually blocked (loopback still available), not just with tools' offline flags
- [ ] Both commands work in a fresh clone and in a secondary git worktree, and two worktrees do not share an environment

## Lint and type rules (state these exactly)

Adapted from rove `615d093`, with the reason comments kept. Ticket 02 adds the banned imports, the scripts config and the positive controls on top of these, and ticket 07 adds tach.

Linter preview is on, at the maintainer's request. Checked 2026-12-08 against ruff 0.17.6 on a scratch package, re-verify at pickup:

- `[lint] preview = true` turns on linter preview only. The formatter's preview stays off.
- With preview on, `ALL` includes three rules about ruff's own suppressions and config:
  - `rule-codes-in-selectors` (RUF201) reports a rule code in `ignore` or `per-file-ignores`, so the config names rules by name;
  - `noqa-comments` (RUF105) reports any `# noqa` or `# ruff: noqa`, so suppressions use `# ruff: ignore[...]`, `# ruff: file-ignore[...]` or `# ruff: disable[...]`;
  - `rule-codes-in-suppression-comments` (RUF106) reports a code inside those, so they name rules by name too.
- Concise output prints rule names, not codes. Controls that look for a rule read `--output-format json`, whose `code` field still holds the code.
- The notice regex below accepts the two-line header, with or without a shebang above it. It rejects a missing notice, a missing SPDX line, a different holder, and the same two lines inside a module docstring.
- The `ruff.toml`, `mypy.ini` and `pytest.ini` below, exactly as written, pass ruff, mypy 2.4.1 and pytest 9.2.0 on a scratch copy of this package shape, with the two-backend fixture and an async test that runs `python -m transect_firth --version` through `anyio.run_process`.
- A sample script that imports `subprocess` and runs `git` by name needs `suspicious-subprocess-import` (S404), and `start-process-with-partial-path` (S607) unless it resolves the full path first. `subprocess-without-shell-equals-true` (S603) did not fire on fixed literal arguments.

`ruff.toml`:

```toml
# Match the package's minimum supported Python, rather than the tooling interpreter.
target-version = "py314"
line-length = 99
src = ["src", "tests"]

[lint]
# Linter preview, at the maintainer's request: ALL also selects rules ruff has not stabilised.
# ruff is exact-pinned, so a preview rule changes only in a reviewed update. The formatter's
# preview stays off.
preview = true
# Check every rule so new Python code cannot silently escape a rule family.
select = ["ALL"]
# Rule names, not codes: preview's rule-codes-in-selectors (RUF201) requires them.
ignore = [
  "missing-trailing-comma",                    # COM812: conflicts with the formatter's commas.
  "single-line-implicit-string-concatenation", # ISC001: conflicts with the formatter's strings.
]

[lint.pydocstyle]
# Google convention chooses compatible docstring spacing and summary rules.
convention = "google"

[lint.flake8-copyright]
# missing-copyright-notice (CPY001) stays on: every Python file opens with the project's notice.
# Anchored at the start of the file (after an optional shebang), with the holder spelled out.
notice-rgx = "\\A(#!.*\\n)?# Copyright \\d{4}(-\\d{4})? Steven Cutting\\n# SPDX-License-Identifier: Apache-2\\.0\\n"

[lint.flake8-tidy-imports]
# Absolute imports only, so a module reads the same wherever it is moved.
ban-relative-imports = "all"

[lint.per-file-ignores]
"tests/**" = [
  "assert",                     # S101: assertions are how pytest states the contract.
  "implicit-namespace-package", # INP001: tests are discovered without an importable package.
]
"scripts/**" = [
  "implicit-namespace-package",   # INP001: repository scripts are standalone, not a package.
  "suspicious-subprocess-import", # S404: scripts run git; the only place subprocess is allowed.
]

# Formatter settings keep their defaults, except the file set. ruff also formats Python blocks
# inside Markdown; those are quotations, and `just format` must never rewrite prose or tickets.
[format]
exclude = ["*.md"]
```

Add another per-file ignore only when a rule fires on code that is right as written, by name, with its code and the reason in the comment. Tests have no `subprocess-without-shell-equals-true` (S603) ignore, unlike pachinko_client's, because they start processes through anyio. Add `print` (T201) to `scripts/**` only if a script prints its verdict, with that reason.

`mypy.ini`:

```ini
[mypy]
# Require complete annotations and reject implicit Any at the Python boundary.
strict = True
# Check every Python source root: the package, its tests and the repository scripts.
files = src, tests, scripts
# Match the package's minimum interpreter, rather than the tooling Python.
python_version = 3.14
# Reject stale suppressions, including those introduced after strict mode changes.
warn_unused_ignores = True
# Report stale module configuration rather than silently accepting it.
warn_unused_configs = True
# Explicitly retain normal traversal: silent or skip would leave modules unchecked.
follow_imports = normal
# Report code mypy proves can never run: a dead branch is an untested branch.
warn_unreachable = True
# Already implied by strict; stated so a strict change cannot drop it.
warn_redundant_casts = True
```

`pytest.ini` (the anyio plugin is configured through the shared fixture, not here):

```ini
[pytest]
# Summarise every non-pass; reject unknown config keys and unregistered markers.
addopts = -ra --strict-config --strict-markers
testpaths = tests
# An xfail that passes is a failure: the expectation it records is stale.
xfail_strict = true
# A warning is a failure, so a deprecation surfaces before it breaks.
filterwarnings =
    error
```

- [ ] The three configs above are in place, with no rule weakened or ignore added. mypy 2.4.1 prints no warning about an unrecognised option; if one is reported, the hand-back says which and why it was changed
- [ ] `missing-copyright-notice` (CPY001) is enforced, not ignored. Every Python file, including tests, scripts and fixtures, opens with the notice below. The holder matches the LICENSE file and the package metadata, and a test or control shows that a file without the notice fails lint

  ```python
  # Copyright <year> Steven Cutting
  # SPDX-License-Identifier: Apache-2.0
  ```

- [ ] Every inline suppression names its rule by name and gives a reason: `# ruff: ignore[rule-name]  reason`, `# type: ignore[code]  reason`. Every per-file ignore carries a comment with the rule's code and the reason
- [ ] No other type checker (pyright, basedpyright, ty) is added

## Before hand-back

- [ ] Rebase onto the current `main`. Resolve conflicts in shared files (`uv.lock`, `Justfile`, `ruff.toml`, `scripts/ruff.toml`, `tach.toml`, the hook configs, the check sequence) by keeping every gate already on `main`, then re-run `just check`
- [ ] Request two adversarial reviews of the branch against `main`: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Fix or rebut each finding, and list each with its verdict and its reviewer
- [ ] The hand-back shows each check failing on a deliberate violation, then passing once it is removed
