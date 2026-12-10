# 04: Coverage floor and wheel smoke test

**Status:** done

**Blocked by:** 01 (Installable receiver package behind one green check), 02 (Banned imports, structured concurrency, no-monkeypatch gate, positive controls)

**What to build:** `just check` proves that tests cover the package, and that the built wheel installs and runs outside the source tree, both as a library and as a command. It waits for 02 because its tests start processes, which must go through anyio under 02's bans.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No receiver behaviour yet: nothing takes, stores, confirms or refuses a file. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

`.coveragerc`, adapted from rove `615d093` and tightened per maintainer decision (2026-12-09) so only the four listed patterns are excluded (`exclude_lines` replaces defaults and empty `partial_branches` clears `# pragma: no branch`):

```ini
[run]
branch = True
source_pkgs = transect_firth
parallel = True
# Measure the Python subprocesses the tests start (the console script, python -m
# transect_firth, the import probe); without it only in-process lines count.
# INI syntax: one value, not the TOML list form.
patch = subprocess

[report]
show_missing = True
precision = 2
include_namespace_packages = True
# The floor is the Justfile's coverage_floor (--fail-under), never also here.
# Exclude only these four patterns (replaces coverage defaults so `# pragma: no cover`
# and bare `...` cannot hide uncovered lines).
exclude_lines =
  ^\s*if (?:typing\.)?TYPE_CHECKING:
  ^\s*if __name__ == (["'])__main__\1:
  ^\s*raise NotImplementedError\b
  ^\s*@(?:typing\.)?overload\b
# Clear the default `# pragma: no branch` exclusion as well.
partial_branches =
```

- [x] The check fails when combined line and branch coverage falls below 95%, with the floor set in exactly one place
- [x] Code run through the installed command in a subprocess counts toward coverage, with parallel data files erased before each run. The tests start those processes through anyio, so the hand-back shows lines from a subprocess counted on both the asyncio and the trio backend. If coverage's subprocess patching misses one of them, it says what was needed instead
- [x] Coverage excludes only the four patterns above
- [x] The check builds the wheel and source distribution, then installs the wheel with its locked runtime dependencies (none yet) into a clean environment, offline. There it checks:
  - the API: `import transect_firth` works, reports the version, and loads no module outside the standard library;
  - the command: `transect-firth --version` and `python -m transect_firth --version` print the version.
- [x] The smoke test can't import the package from the source tree, and can't pick up an old wheel
- [x] The smoke test is a repository script in `scripts/`, so it may use `subprocess`
- [x] The source distribution is built from an allowlist that leaves out tickets, CI config, fixtures, scratch files and the container build files
- [x] `just check` still needs no network after `just initialize`

## Before hand-back

- [x] Rebase onto the current `main`. Resolve conflicts in shared files (`uv.lock`, `Justfile`, `ruff.toml`, `scripts/ruff.toml`, `tach.toml`, the hook configs, the check sequence) by keeping every gate already on `main`, then re-run `just check`
- [x] Request two adversarial reviews of the branch against `main`: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Fix or rebut each finding, and list each with its verdict and its reviewer
- [x] The hand-back shows the smoke test failing on a deliberately broken wheel, and the floor failing on an untested branch, then both passing
