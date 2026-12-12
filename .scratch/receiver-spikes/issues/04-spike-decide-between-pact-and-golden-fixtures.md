# 04: Spike: decide between Pact and golden fixtures for the push contract

**Status:** ready-for-agent

**Blocked by:** 03 (Spike: evaluate Pact for the push contract)

**External precondition:** the maintainer's authorization for web research. Ask before starting if it hasn't been given.

**What to build:** Enough evidence for the maintainer to choose how this receiver and Transect's client are kept in step on the push contract: Pact, shared golden fixtures, or a mix. Spike 03 recommended golden fixtures without Pact ([decision 0016](../../../docs/decisions/0016-pact-for-the-push-contract.md), [research](../research/03-pact-for-the-push-contract.md)). The maintainer left the choice open on 2026-12-11 and asked for a spike dedicated to exploring further. This spike builds both approaches far enough to compare them on the same cases, rather than by reading alone.

The spike delivers:

- a research file, `.scratch/receiver-spikes/research/04-pact-and-golden-fixtures.md`;
- an update to decision 0016, which stays **Proposed** until the maintainer approves it;
- prototypes in `ai_tmp/` only.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No product code: nothing under `src/`, `tests/` or the project's dependencies changes. Nothing is added to Transect. Throwaway code lives in `ai_tmp/` only and follows bootstrap 02's bans in its own code. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

## The push contract (a fixed input)

The maintainer set the baseline to Transect `main` at `0902c4d7` on 2026-12-11. Read [ticket 45's "The request as chosen"](https://github.com/BiscuitBin/transect/blob/0902c4d7/.scratch/client-spec/issues/45-decide-the-file-layouts-types-and-constraints.md#L306-L323) in full; it replaces spike 03's ticket 40 summary:

- `PUT /v1/runs/<run id>/files/<file number>`, a closed DuckDB file as the body, `Content-Type: application/vnd.transect.duckdb; version=1`;
- `201` for a first store and `200` for a repeat with a matching SHA-256, both with the confirmation body; `422` with the refusal body for a whole repeat whose bytes differ while the receiver still holds the stored file's hash, and as the only refusal; `200` for a whole repeat whose hash the receiver no longer holds, even if its bytes differ;
- ordinary failures, never a repeat or a refusal, for a push of a file still being stored and for a body that ends short of `Content-Length`;
- `415`, `500` (unreadable file, mismatched inner run id or file number, broken producer data, broken layout rule) and everything else are ordinary failures.

The receiver's stack is FastAPI on Anycorn ([decision 0015](../../../docs/decisions/0015-server-stack-and-cli.md), Accepted).

## Questions

- [ ] Build a small receiver stand-in on FastAPI and Anycorn in `ai_tmp/`, and both checks against it: Pact provider verification (`pact-python` 4.x, with a gzipped pact file committed and decompressed into a temporary directory, as spike 03's Codex review found fits the 768 KiB hook limit) and a golden-fixture replay over `httpx2`'s ASGI transport. Run both on asyncio and trio.
- [ ] Seed contract regressions into the stand-in and record which approach catches each. Give both suites explicit provider states (hash held, hash forgotten, store in progress). Examples: `200` instead of `201` for a first store; a refusal body missing a key; a repeat confirmed without comparing while its hash is still held; a forgotten-hash repeat refused instead of confirmed; a short body or a push during an unfinished store refused instead of failing ordinarily; a mismatched run id answered `422`; a redirect. Include regressions inside the DuckDB file (producer data, layout rules) as well as on the wire.
- [ ] Both suites test the receiver only, so neither can show whether Transect's client keeps or deletes a file. Say which client-side checks need consumer tests with controlled responses (for example, that FastAPI's `422 {"detail": ...}` is treated as an ordinary failure, not a refusal), and mark that behaviour Unverified until the client's parser is exercised.
- [ ] What each approach costs to keep current as Transect's contract moves (tickets 43 to 45 changed it within days), and who updates what in which repository.
- [ ] Transect's side for each: dependencies and CI for Pact consumer tests in its Rust core and `transectpy` (re-verify spike 03's crate counts), and the golden-fixture export recipe the maintainer has already agreed to plan.
- [ ] Whether a mix makes sense, for example golden fixtures for the file's contents and Pact for the HTTP answers, and what it would cost.

## Deliverables

- [ ] Every claim cites a primary source, with its link and the date it was read. Anything not checked is marked "Unverified"
- [ ] The research file answers each question with the regression table from the prototypes
- [ ] Decision 0016 is updated with a recommendation and the maintainer's remaining questions, and lists the Transect-side work either way
- [ ] The research file lists the follow-up tickets the recommendation implies, in this repo and in Transect, without writing them

## Before hand-back

- [ ] Rebase onto the current `main`, keeping every gate already there, then re-run `just check`
- [ ] Request two adversarial reviews of the research file and the decision record: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Ask the reviewers to open the cited sources and challenge each claim. Fix or rebut each finding, and list each with its verdict and its reviewer
