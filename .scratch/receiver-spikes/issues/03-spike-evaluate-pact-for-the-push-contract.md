# 03: Spike: evaluate Pact for the push contract

**Status:** ready-for-agent

**Blocked by:** 01 (Spike: an embeddable or host-managed S3-compatible store for uploads), bootstrap 03 (Agent and contributor guide, terminology, decision records)

**External precondition:** the maintainer's authorization for web research. Ask before starting if it hasn't been given.

**What to build:** A recommendation, adopt Pact (<https://docs.pact.io>) or not, for keeping transect's client and this receiver in step on the push contract. The receiver would be the Pact provider. The consumer is transect's client: its Rust core, and `transectpy`, its Python wheel. Spike 01 comes first because its recommendation may change the contract being tested.

The spike delivers:

- a research file, `.scratch/receiver-spikes/research/03-pact-for-the-push-contract.md`;
- a **Proposed** decision record in the decisions folder. It adopts nothing until the maintainer approves it;
- a prototype in `ai_tmp/` only, if one is needed to answer a question.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No product code: nothing under `src/`, `tests/` or the project's dependencies changes. Nothing is added to transect. Throwaway code lives in `ai_tmp/` only. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

## The push contract (a fixed input)

Transect ticket 40's hand-back (`BiscuitBin/transect` at `7937dd9`, `.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md`) fixes what transect's client sends; spike 01's ticket summarises it. The body is a binary DuckDB file, `Content-Type: application/vnd.transect.duckdb; version=1`. The 200 and 422 answers have fixed JSON bodies. Ticket 40 fixes no body for 415, 500 or the other ordinary failures: only their status matters to the client. An option that changes what transect's client sends is a transect-side decision for the maintainer, and the spike says so.

Checked 2026-12-08, re-verify at pickup: pact-python 4.2.0 is current, and its only dependency is `pact-python-ffi` (plus `typing-extensions` below Python 3.13), so it brings no httpx.

## Questions

- [ ] Does Pact V4 handle a binary `application/vnd.transect.duckdb` request body, and what can a contract say about it: exact bytes, content type only, or a matcher? Can it check what is inside the DuckDB file, or only the transport?
- [ ] How does provider verification work with pact-python 4.x against this receiver: a real listening server or in process, provider states (for example "file 3 of run X is already stored", for a repeat), and running under anyio on both backends without the banned modules in this repo's code?
- [ ] How would pact files reach the provider: committed files or a Pact Broker (hosted or self-run), and what each costs to run
- [ ] What would transect have to add: Pact consumer tests in its Rust core and in `transectpy`, their dependencies, and their CI. That is transect's decision, for the maintainer
- [ ] Alternatives, at least shared golden fixtures: sample DuckDB files and the expected answers, published by transect at a recorded commit, with this receiver's tests replaying them. Compare effort, drift caught and dependencies

## Deliverables

- [ ] Every claim cites a primary source, with its link and the date it was read. Anything not checked is marked "Unverified"
- [ ] The research file answers each question and compares Pact with the alternatives
- [ ] The Proposed decision record recommends adopting Pact or not, and lists the transect-side work either way
- [ ] The research file lists the follow-up tickets the recommendation implies, in this repo and in transect, without writing them

## Before hand-back

- [ ] Rebase onto the current `main`, keeping every gate already there, then re-run `just check`
- [ ] Request two adversarial reviews of the research file and the decision record: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Ask the reviewers to open the cited sources and challenge each claim. Fix or rebut each finding, and list each with its verdict and its reviewer
