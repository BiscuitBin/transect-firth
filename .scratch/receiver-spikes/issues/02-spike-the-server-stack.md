# 02: Spike: the server stack

**Status:** done

**Blocked by:** 01 (Spike: an embeddable or host-managed S3-compatible store for uploads), bootstrap 02 (Banned imports, structured concurrency, no-monkeypatch gate, positive controls), bootstrap 03 (Agent and contributor guide, terminology, decision records)

**External precondition:** the maintainer's authorization for web research. Ask before starting if it hasn't been given.

**What to build:** A recommendation, with evidence, for the receiver's HTTP server stack and its command-line framework, and the list of tickets that build the skeleton on it. Spike 01's recommendation informs it: if the bytes go to an object store, the stack's job changes.

The spike delivers:

- a research file, `.scratch/receiver-spikes/research/02-the-server-stack.md`;
- a **Proposed** decision record in the decisions folder. It adopts nothing until the maintainer approves it;
- a prototype in `ai_tmp/` only.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No product code: nothing under `src/`, `tests/` or the project's dependencies changes. Throwaway code lives in `ai_tmp/` only. The prototype follows the bootstrap 02 bans in its own code, so the result holds for this repo. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

## The push contract (a fixed input)

Transect ticket 40's hand-back (`BiscuitBin/transect` at `7937dd9`, `.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md`) fixes what transect's client sends. Spike 01's ticket summarises it; read the hand-back in full. What bears most on the stack:

- one `POST /v1/runs/<run id>/files/<file number>` per closed DuckDB file, 25 MiB by default and configurable, with `Content-Type: application/vnd.transect.duckdb; version=1`;
- 200 confirms only after the whole file is stored safely; 422 is the only refusal; 415 for an unknown format version; 500, never a refusal, for a file the receiver cannot read or whose run id or file number inside differs from the request's;
- every answer other than 200 or 422 is an ordinary failure, which the client retries for ever;
- by default one whole attempt has 30 seconds; the client reads at most 64 KiB of the body and follows no redirect.

An option that changes what transect's client sends is a transect-side decision for the maintainer, and the spike says so wherever one comes up.

## Candidates

- Frameworks: Starlette, Litestar, FastAPI, and raw ASGI.
- Servers: Hypercorn and Granian. uvicorn is believed to be asyncio-only; verify it.
- Command line: stdlib argparse, as bootstrap ships, or Typer. alliumpy, a development dependency, requires `typer>=0.29.2,<0.30`, so a Typer choice must fit inside that range while alliumpy is installed.

## Criteria

- [x] Structured concurrency under the bans: the app's lifespan and background work run in anyio task groups the app owns, with nothing detached, and this repo's code imports no banned module
- [x] The app runs, and its tests run, on both the asyncio and the trio backend
- [x] Streaming a 25 MiB body to disk (or to spike 01's store) with back-pressure, never holding it whole in memory, and answering within the 30-second attempt
- [x] The answers ticket 40 requires, each from the right place: 200, 422, 415 and 500
- [x] An oversize body. A 413 is an ordinary failure to the client, so it would retry that file for ever and never delete it; a 422 deletes it and counts its rows as lost. The spike sets out both and puts the choice to the maintainer as a contract question for transect, rather than choosing
- [x] Graceful shutdown: a push in progress either finishes and confirms, or gets no 200
- [x] Where opening a pushed DuckDB file happens (duckdb 2.0.1 checked 2026-12-08), and through which anyio API: `to_thread`, `to_process` or a supervised process
- [x] The size of each stack's dependency closure, and whether any brings httpx, respx or a mock library into the lockfile (bootstrap 02's deny list)
- [x] In-process testing through httpx2's ASGI transport, with no real socket
- [x] The command-line framework, argparse or Typer

## Deliverables

- [x] Every claim cites a primary source, with its link and the date it was read. Anything not checked is marked "Unverified"
- [x] The prototype is one route that streams a body to disk and answers as ticket 40 says, served by the recommended server on both backends, and tested in process through httpx2's ASGI transport
- [x] The Proposed decision record names the recommendation and the questions only the maintainer can answer
- [x] The research file lists the follow-up tickets, without writing them: at least the skeleton on the chosen stack, the httpx2 test harness, and turning on tach's unused-external-dependencies rule with the first runtime dependency

## Before hand-back

- [x] Rebase onto the current `main`, keeping every gate already there, then re-run `just check`
- [x] Request two adversarial reviews of the research file and the decision record: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Ask the reviewers to open the cited sources and challenge each claim. Fix or rebut each finding, and list each with its verdict and its reviewer *(Hydrogen `gemini-4-hydrogen-xhigh` swarm review + orchestrator Codex adversarial review of `8e77b4d`, both read-only with verified unchanged hashes; all 8 Hydrogen and 10 Codex findings pasted verbatim and resolved with verdicts in PR #17)*
