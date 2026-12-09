# 07: Module boundaries with tach

**Status:** ready-for-agent

**Blocked by:** 01 (Installable receiver package behind one green check), 05 (Commit hooks and text hygiene)

**What to build:** The package's internal architecture is declared and enforced by tach (<https://github.com/tach-org/tach>), so a boundary can't be crossed silently. At this stage there are two layers. The `entrypoint` layer holds `transect_firth.cli` and `transect_firth.__main__`. The `core` layer holds `transect_firth`, the rest of the package. The entry point may import the core; the core may never import the entry point. tach also checks that every third-party import in `src` is a declared runtime dependency.

`transect_firth.__main__` is a module of its own. It imports the entry module, and if it were left inside `transect_firth` it would put a core-to-entrypoint import in the core.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No receiver behaviour yet: nothing takes, stores, confirms or refuses a file. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

## Configuration (state this exactly)

`tach.toml`. Checked 2026-12-08 against tach 0.35.3 on a throwaway copy of ticket 01's package shape (re-verify at pickup):

- the clean layout passes `tach check` and `tach check-external`;
- `transect_firth/__init__.py` importing `transect_firth.cli` fails `tach check` with a layer error ("Layer 'core' ('transect_firth') is lower than layer 'entrypoint'");
- a module importing `requests`, which is undeclared, fails `tach check-external`;
- with `unused_external_dependencies` off and no runtime dependencies, both commands pass.

```toml
source_roots = ["src"]
exclude = ["**/__pycache__", "build/", "dist/", "tests/", "scripts/"]
# Fail on declared dependencies that are no longer used.
exact = true
forbid_circular_dependencies = true
# Every cross-layer dependency is declared, even when the layer order would allow it.
layers_explicit_depends_on = true
# Type-only imports respect the boundaries too.
ignore_type_checking_imports = false
# Every file under src belongs to a declared module.
root_module = "forbid"
# Highest first: a layer may depend on the layers below it, never above.
layers = ["entrypoint", "core"]

# `python -m transect_firth`: only hands over to the entry module.
[[modules]]
path = "transect_firth.__main__"
layer = "entrypoint"
depends_on = ["transect_firth.cli"]

[[modules]]
path = "transect_firth.cli"
layer = "entrypoint"
depends_on = ["transect_firth"]

[[modules]]
path = "transect_firth"
layer = "core"
depends_on = []

# The entry point uses the core only through what it exposes.
[[interfaces]]
from = ["transect_firth"]
expose = ["__version__"]

[rules]
unused_ignore_directives = "error"
require_ignore_directive_reasons = "error"
# Off during bootstrap: the package has no runtime dependencies yet. The ticket that adds the
# first one turns this to "error".
unused_external_dependencies = "off"
```

## Acceptance

- [ ] tach is an exact-pinned development dependency at the latest release (0.35.3 checked 2026-12-08, re-verify at pickup), not a runtime one
- [ ] The configuration above is in place. Extra modules, layers or interfaces are added only as the code needs them, each in the same change as that code
- [ ] `just boundaries` runs `tach check` and `tach check-external`, offline, and is part of `just check`
- [ ] A local prek hook runs `just boundaries` when a Python file, `tach.toml` or `pyproject.toml` changes, with `pass_filenames: false`, and the hand-back shows it firing on a commit
- [ ] Undeclared third-party imports fail `tach check-external`. Unused declared dependencies are not checked yet (see the rule comment); the decision record says that the ticket adding the first runtime dependency turns the rule on, and that ticket's text must say so when it is written
- [ ] Verified against the real ticket 01 package, not only a throwaway copy
- [ ] Every `tach-ignore` comment carries a reason, and an unused one fails the check
- [ ] Positive controls (ticket 02's pattern) prove the gate still fires. Each runs on a throwaway copy, never on the real `src`:
  - a core module importing the entry module fails `tach check`;
  - an import of an undeclared third-party package fails `tach check-external`.
- [ ] A decision record covers:
  - the layers, and why the core may never depend on the entry point;
  - why `__main__` is its own module;
  - that tach enforces the boundary statically, while the import test and the wheel smoke prove it at run time.

  If the decisions folder doesn't exist yet (ticket 03 owns its index), create it with the short Status, Context, Decision, Consequences format.

## Before hand-back

- [ ] Rebase onto the current `main`. Resolve conflicts in shared files (`uv.lock`, `Justfile`, `ruff.toml`, `scripts/ruff.toml`, `tach.toml`, the hook configs, the check sequence) by keeping every gate already on `main`, then re-run `just check`
- [ ] Request two adversarial reviews of the branch against `main`: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Fix or rebut each finding, and list each with its verdict and its reviewer
- [ ] The hand-back shows each control failing, then passing once it is removed
