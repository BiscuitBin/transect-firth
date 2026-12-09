# 03: Agent and contributor guide, terminology, decision records

**Status:** ready-for-agent

**Blocked by:** 01 (Installable receiver package behind one green check)

**What to build:** An agent or person new to the repo can learn what transect-firth is for, set it up, make a change, and know when it is done. They use the same domain words as Transect.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No receiver behaviour yet: nothing takes, stores, confirms or refuses a file. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

## Guides

- [ ] `AGENTS.md` is the single source of agent instructions, and `CLAUDE.md` contains only `@AGENTS.md`
- [ ] `AGENTS.md` covers:
  - the purpose: the MVP receiver for Transect, which transect's client pushes closed DuckDB database files to; not transect's test receiver;
  - that the push contract is transect's (ticket 40's hand-back, `BiscuitBin/transect` at `7937dd9`), and a change to it is a transect-side decision for the maintainer;
  - `just initialize`;
  - "done" means `just check` passes, and a check is never weakened to get there;
  - test-first;
  - one worktree per ticket;
  - tickets in `.scratch/<feature>/issues/NN-slug.md` (tracked), with `**Status:**` and then `**Blocked by:**` directly under the title;
  - scratch space in `ai_tmp/` (gitignored);
  - structured concurrency on anyio only, for tasks, threads and processes; only `scripts/` may import `subprocess`;
  - pytest only, with no unittest, no mock libraries and no white-box testing. HTTP is faked with httpx2's own transports, and other collaborators with small hand-written fakes;
  - monkeypatching only where nothing else works, with a `# monkeypatch: <reason>` marker;
  - dynamic imports (`importlib.import_module`, `__import__`) of a banned module are a review item;
  - suppressions name the rule and a reason: `# ruff: ignore[rule-name]  reason`, `# type: ignore[code]  reason`;
  - not depending on, copying from or installing biscuit-games-tooling;
  - the adversarial reviews every ticket asks for: Codex and Antigravity (`agy`), each the other's fallback;
  - which actions need explicit authorization: push, open a pull request, change GitHub settings, publish a release or an image.
- [ ] `AGENTS.md` points to the recipe list (`just --list`) instead of repeating it, and stays short enough to read in full every session
- [ ] The README states the goal: the MVP receiver for Transect. It says no receiver features exist yet, links ticket 40's hand-back for the contract, and shows how to run the command from source
- [ ] A contributing guide covers setup, the check, and secondary worktrees
- [ ] `CHANGELOG.md` follows Keep a Changelog, with an `Unreleased` section that records the bootstrap

## Terminology

- [ ] A terminology page adopts Transect's vocabulary for names in code, docs and, later, the API. It links each term to its source at a recorded commit, `BiscuitBin/transect` `7937dd9` or newer:
  - from `docs/project/glossary.md`: run, database file, hand-over, endpoint and collector;
  - from ticket 40's hand-back (`.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md`), which the glossary doesn't yet list: run id, file number, push, confirmation and refusal.
- [ ] The page records how "receiver" relates to transect's "collector". The glossary defines the collector as "the service that is handed stored rows", outside transect, and the endpoint as the collector's HTTP address. Ticket 40's hand-back speaks of "the receiver" and of "the receiver's address", and transect's `CONTEXT.md` says "a real collector and object storage come later". Quote each source, and ask the maintainer whether this repo is the collector, a first collector, or something else; record the answer, or record that the question is open
- [ ] The page lists words to avoid, each with the term to use instead:
  - "upload" for a push. "Upload" is kept for an object-store operation (spike 01);
  - "ack" or "acknowledgement" for a confirmation;
  - "reject" for a refusal: transect already uses `rejected_queue_full` for something else;
  - "session" for a run;
  - "chunk", "batch" or "segment" for a database file.

## Decision records

- [ ] A decisions folder has a short format (Status, Context, Decision, Consequences) and an index. Status is one of Proposed, Accepted or Superseded
- [ ] It holds records for:
  - the toolchain: uv, hatchling, just and prek;
  - the Python 3.14 floor, with 3.15 as the tooling interpreter, and CI on both. A deployed service needs no wider floor, and 3.14 leaves a margin for dependencies slow to ship 3.15 wheels;
  - the dependency pinning policy: runtime dependencies as ranges, development tools as exact pins, and the lockfile as the real pin;
  - not using biscuit-games-tooling;
  - httpx2 over httpx: httpx is unmaintained, and respx only patches httpx. The httpx2 test harness arrives with the post-spike skeleton.
- [ ] Records that other tickets own are written there, and this ticket leaves room for them in the index: 02 (structured concurrency; test doubles), 05 (the secrets scanner, taplo), 06 (specs), 07 (module boundaries), 13 (the container image), 14 (release targets), and the spikes' Proposed records

## Before hand-back

- [ ] Rebase onto the current `main`. Resolve conflicts in shared files (`uv.lock`, `Justfile`, `ruff.toml`, `scripts/ruff.toml`, `tach.toml`, the hook configs, the check sequence) by keeping every gate already on `main`, then re-run `just check`
- [ ] Request two adversarial reviews of the branch against `main`: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Fix or rebut each finding, and list each with its verdict and its reviewer
- [ ] Following only these docs in a fresh clone reaches a green `just check`
