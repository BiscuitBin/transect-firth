# 01: Build the first receiver

**Status:** built; waiting for the maintainer's review

**Blocked by:** none

**What to build:** The smallest correct receiver that Transect's client can really push to: `transect-firth serve` takes closed database files over HTTP, checks each one, stores it on local disk, records that it was stored, and answers as Transect's push contract says.

**Authority:** On 2026-12-26 the maintainer asked for Transect to be implemented "end to end in full", with one writer and one pusher in the client, to "reduce ... load on the collector". The supervisor of that work relayed the instruction and judged that "end to end" includes a receiver. The maintainer did not name this repository and has not been asked. See [Not approved](#not-approved).

**Constraints:** The push contract belongs to Transect ([ticket 45 at `0902c4d7`](https://github.com/BiscuitBin/transect/blob/0902c4d7/.scratch/client-spec/issues/45-decide-the-file-layouts-types-and-constraints.md#L225-L323)); do not change it. Do not depend on, copy from or install biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

## Scope

- [x] The specification first ([decision 0010](../../../docs/decisions/0010-allium-spec-gate.md)): `serve`, the push route's answers in the contract's order, and the health check
- [x] The runtime dependencies [decision 0015](../../../docs/decisions/0015-server-stack-and-cli.md) names, and `starlette`, which it does not, as ranges, with every check that asserted there were none changed in the same change
- [x] `FileStore`: stream to a staging file while hashing, flush, publish with a rename, flush the directories. A start removes staging files
- [x] `Ledger`: one SQLite table that never forgets that a file was stored
- [x] `DuckDBValidator`: layout version 1, checked in a child process for each file. A file may hold rows of several runs, each with its row in `transect.producers`
- [x] `transect-firth serve --data-dir <dir> [--host] [--port] [--max-file-size]`, with `--version` and `--help` as they were. SIGTERM and SIGINT end it cleanly
- [x] `PUT /v1/runs/{run_id}/files/{file_number}` and `GET /healthz`, with every answer of the contract tested in process on both backends, and a body that ends short tested against a really bound server
- [x] A [how-to for running it](../../../docs/run-the-receiver.md), a [decision record](../../../docs/decisions/0017-first-receiver.md) for what this work chose, and the changelog

**Not built:** object storage, clearing out stored files, forgetting old hashes, sign-in, TLS, metrics, a low-disk answer, fairness between runs, and contract fixtures shared with Transect.

## Not approved

These are this work's own choices. The maintainer may overturn any of them.

- **Building it at all.** That this repository is part of "end to end in full" is the supervisor's reading.
- **Local disk with a SQLite ledger.** [Decision 0014](../../../docs/decisions/0014-s3-compatible-store-for-uploads.md) proposes it and is still Proposed: on 2026-12-15 the maintainer left the storage direction "not decided yet". It sits behind the `FileStore` and `Ledger` protocols so that it can be replaced.
- **One ledger table instead of 0014's two.** The second table exists so that old hashes can be forgotten cheaply, and nothing forgets hashes yet. The hash column allows NULL, so a forgotten hash can already be represented.
- **A failed record leaves its file in place.** 0014 deletes the file when a fresh read shows no record. A record whose write failed can still reach the disk, so the file stays until the next push of it replaces it.
- **The layout check's limits.** The spikes used 128 MB for DuckDB and 512 MiB of address space, which cannot check a keyed state table of ordinary size. The check uses 256 MB, spills to disk past it, and has 2 GiB of address space, two checks at a time and 25 seconds for each.
- **A start deletes no file under `runs/`.** 0014, and the brief for this work, have it delete those with no ledger row. With a ledger that was lost or restored from an older copy, that destroys confirmed files.
- **A rename instead of 0014's hard link and unlink** to publish a file.
- **`serve` runs on trio,** because on asyncio pushed bodies can collect in memory.
- **The largest file,** 256 MiB by default. No document gives one.
- **`starlette` as a direct dependency,** the one addition to decision 0015's list.
- **No ASGI lifespan in the app,** and `--help` does not mention `serve`.
- **Layout rules beyond ticket 45's list for the `500`.** The check applies every rule that ticket 45 states for the layout, as this work reads it. A rule read wrongly would answer `500` to a good file.
- **The answers the contract does not name:** `404` for a bad path, `411` without `Content-Length`, `400` for a body of another length, `405` for another method, and `503` for a file still being stored.
- **One receiver for each data directory,** held by a lock.

## Before hand-back

- [x] `just check` passes
- [ ] The two adversarial reviews this repository asks for. Codex and Antigravity cannot run in this environment, so three reviews by a second model in the same session stand in. Their findings are below

## Hand-back

Built on 2026-12-26 on `d98f3af`, in three stages: first the storage, the ledger and the layout check, then the HTTP application, the command, the how-to and the decision record, then the answers to the review findings below.

- **The gate.** `just check` ends with `wheel_smoke cli: transect-firth 0.0.0 verified via console script and python -m`. It was run in the worktree with every new file staged, because the `lint` step reads tracked files only: 1,050 tests passed, and coverage was 99.39%.
- **The contract.** `tests/test_app.py` has a test for every answer in the contract's table, in process on both backends. `tests/test_serving.py` pushes to a really bound Anycorn: a body that breaks off, a client that goes away, early answers to a client that sends its whole body first, within the 64 MiB that the receiver reads and past it, and a stop during a push. It also sends sixteen bodies at once and checks that the memory of the process stays bounded, on Linux, where `/proc` gives the peak. It also runs `transect-firth serve` as a process of its own, pushes to it, stops it with SIGTERM, SIGINT and SIGKILL, and starts it again on the same data.
- **The adversarial reviews.** Neither tool is installed in the environment this was built in, so neither review has been run: `sh: 1: codex: not found` and `sh: 1: agy: not found`. Three reviews by a second model in the same session stand in for them, each with one lens. See [Review findings](#review-findings).
- **Not run.** `just image` and `just image-smoke` need a Docker daemon, which the environment does not have. The image has not been built with the new dependencies.
- **Not tested.**
  - No file written by Transect's own client has been pushed. Every database file in the tests is made by `tests/database_files.py`, which is this repository's reading of ticket 45.
  - Power loss. The `fsync` calls and SQLite's `synchronous = FULL` are there as decision 0014 gives them, but no test would fail without them.
  - A memory-limited container.
- **For the maintainer.** Everything under [Not approved](#not-approved), which [decision 0017](../../../docs/decisions/0017-first-receiver.md) records as Proposed.

### Review findings

Three reviewers examined the work of the first two stages: `contract` (Transect's push contract), `rules` (this repository's rules, tests and claims) and `durability` (storage, concurrency and limits). All were a second model in the same session, standing in for Codex and Antigravity. Each finding was checked again before it was fixed, by a test that failed, by measuring, or by reading the code. Tests named here are in `tests/`.

| Finding | Verdict | Resolution |
| --- | --- | --- |
| `contract` PC-1: a position held twice by a run in two tables passed the layout check | Fixed | One query over every listed table replaces the one for each table. `test_each_broken_rule_is_found` |
| `contract` PC-2: with two format declarations, the first one decided | Fixed | `415` unless there is one `Content-Type` with one `version`. `test_an_unknown_format_is_415_on_a_first_push_and_on_a_repeat` |
| `rules` LENS-1: no test held the order of file first, record second | Fixed | `test_a_file_that_cannot_be_published_is_not_recorded` and `test_a_file_that_cannot_be_published_is_500_and_has_no_record`; both fail with the order reversed |
| `rules` LENS-2: `404` and `405` for no route had another body, no drain and no log line | Fixed | They are answered as every other failure is. `test_a_push_to_no_route_is_logged_and_its_body_is_read` |
| `rules` LENS-3: the check's address space limit, kill and slots could go without a test failing | Fixed | `test_a_check_past_its_address_space_fails`, `test_a_cancelled_check_ends_its_process` and `test_a_check_waits_for_a_slot`; each fails without what it covers, the first on Linux only |
| `rules` LENS-4: surviving a power loss was worded as verified | Fixed; the rest is a stated limit | The specification, decision 0017 and "Not tested" above say what is shown. `test_the_ledger_is_in_wal_mode` covers the one setting that can be read back |
| `rules` LENS-5: the specification said a dropped file leaves nothing behind | Fixed | The specification and the how-to say what stays, and `test_a_file_that_cannot_be_recorded_is_500` checks it |
| `rules` LENS-6: decision 0015's test past the drain bound was missing | Fixed | `test_a_longer_body_than_is_read_harms_nothing`, on a real socket |
| `rules` LENS-7: the ticket left out `starlette`, the quoted errors and that the real client was never run | Fixed | Added above |
| `rules` LENS-8: decisions 0003 and 0011, both Accepted, were edited in place | Fixed | Both are back to their accepted text, and decision 0017 records what changed |
| `durability` F1: on asyncio, bodies sent at once collected in memory | Fixed | `serve` runs on trio. `test_bodies_sent_at_once_do_not_pile_up_in_memory` |
| `durability` F2: a start with an old or partly copied ledger deleted confirmed files | Fixed | A start deletes no file under `runs/`, and the guard against a missing ledger went with the deletion. `test_a_start_never_deletes_a_file_under_its_name` |
| `durability` F3: a start took longer with every stored file | Fixed | Nothing is scanned any more, by the change for F2 |
| `durability` F4: a layout check outlived a killed receiver | Fixed | The process ends itself one second after its time. `test_a_check_ends_without_its_receiver` |
| `durability` F5: the hard link protected nothing | Fixed | One atomic rename. `test_a_file_whose_record_failed_is_replaced_by_the_next_push` |
| `durability` F6: of several new directories above the data directory, only the last was flushed | Fixed; not testable here | Each new directory's parent is flushed. `test_a_kept_file_and_its_record_survive_a_restart` creates two levels, but no test sees a flush |
| `durability` F7: a file of the default largest size could take longer than the client waits | Fixed | The default is 256 MiB instead of 1 GiB, and decision 0017 and the how-to relate it to the two times |
