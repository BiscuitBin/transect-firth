# 0017: The first receiver

## Status

Proposed (2026-12-26). It is built, under [ticket 01](../../.scratch/receiver/issues/01-build-the-first-receiver.md), but the maintainer has approved neither the building of it nor the choices below.

## Context

On 2026-12-26 the maintainer asked for Transect to be implemented "end to end in full", with one writer and one pusher in the client, to "reduce ... load on the collector". The instruction did not name this repository. The supervisor of that work read "end to end" as including a receiver that the client can really push to, and had the smallest correct one built here.

[Decision 0015](0015-server-stack-and-cli.md) (Accepted) gives the HTTP stack, the command line and the way a file is checked. Transect's push contract at `0902c4d7` gives the answers and their order. Two things had no accepted decision:

- **Storage.** [Decision 0014](0014-s3-compatible-store-for-uploads.md) proposes local disk with a SQLite ledger. It is Proposed, and on 2026-12-15 the maintainer left its direction "not decided yet".
- **What neither document says,** such as the largest file, the check's limits, and the answer to a push without `Content-Length`.

## Decision

**Storage** follows decision 0014's proposal, behind the `FileStore` and `Ledger` protocols, so that choosing another store replaces two classes and changes no answer. It departs from 0014 in these ways:

- One ledger table instead of two. The second exists so that old hashes can be forgotten cheaply, and nothing forgets hashes yet. The hash column allows NULL, so a forgotten hash already has a place, and a repeat of such a file is confirmed without comparing.
- A file whose record failed to be written stays on disk instead of being deleted, because the failed write may still have reached the disk. The next push of it replaces it.
- A start deletes no file under `runs/`, with or without a ledger row. 0014 deletes those without one, and so did this work at first. But a missing row can also mean that the ledger was lost, copied without its `-wal`, or restored from an older copy, and then a start would silently destroy files that were confirmed and that no client still has. An unconfirmed file left there costs only its disk space until its next push replaces it. It also leaves a start with nothing to scan, however many files are stored.
- A file is published with one atomic rename instead of 0014's hard link and unlink with a rename when the name is taken. Both end with the same file under the name, and the rename needs no hard links from the volume.
- A start takes a lock on the data directory.
- No watermarks and no `507`. A full disk is a `500`.

**The push route** adds these to the contract, each an ordinary failure:

- `404` for a path that does not name a lower-case hyphenated run id and a file number in range.
- `411` for a push without `Content-Length`. Without it, nothing tells a whole body from a short one.
- `400` for a body that is not `Content-Length` bytes long.
- `503` for a file that is still being stored. A push holds its file from just before it looks it up, so two repeats that arrive within the same moment can also get one `503` between them.
- `415` also for a push that declares its format more than once, so that the answer never depends on which declaration is read.
- Every ordinary failure has the body `{"error": "<text>"}`, a line in the log and its body read as below. That includes `404` and `405` for a request that matches no route, so a client with a wrong endpoint or the old `POST` can be seen. It does not include a request the HTTP server itself rejects as malformed, such as a path that is not UTF-8: that gets a bare `400` with no body and no line in the log. The reason a file broke the layout goes to the log only, since it can quote the file.

**The body is read before an early answer,** up to 64 MiB and 15 seconds, as decision 0015 asks. Past that the answer carries `Connection: close`, and whether it arrives is best effort. A test on a real socket sends 80 MiB before it reads, as decision 0015 asked: it accepts either the answer or a reset, and checks that nothing is stored and that the next push is served.

**`serve` runs on trio.** On asyncio, anyio 4.16.0 starts reading a connection as soon as it is accepted, and pauses only when the application is waiting for bytes. A client that sends its body right after the head, as Transect's does, can stay ahead of the disk, and then the whole body collects in memory: two pushes of 1 GB took the process to 1.9 GB. On trio the same pushes stayed at 76 MB. The missing pause has not been reported to anyio.

**The layout check** runs with 256 MB for DuckDB, 2 GiB of address space, 25 seconds, and two checks at a time. Spike 02's 128 MB and 512 MiB could not check a keyed state table of ordinary size. It allows several producers in one file, as Transect's ticket 43 does, and applies every rule that ticket 45 states for the layout, not only the ones it lists for the `500`. The process also ends itself one second after its time, for when the receiver was killed and cannot end it. The address space limit is set on Linux only: macOS does not enforce it, and a check there runs without it.

**The largest file** is 256 MiB by default. No document gives a number. Transect's client closes a file at 25 MiB and gives a push 30 seconds, and the check has 25 of its own. On the 4-CPU machine this was built on, a 185 MiB file was stored in 2.7 seconds, and three at once in 5.6; a 1 GB file took 17 to 19 seconds alone and about 30 for two at once. A file whose check takes more than 25 seconds gets `500` every time, so raise the limit only on a machine that is fast enough.

**The app has no ASGI lifespan.** `serve` opens the storage around the server, and answers the server's lifespan events itself. Starlette reports a cancelled lifespan as a failed one, which hid the reason for a failed start. This also leaves FastAPI's automatic OpenTelemetry export off.

**`transect-firth serve` is Typer; everything else stays argparse,** so that `--version`, `--help` and usage errors stay exactly as they were. `--help` therefore does not mention `serve`.

**`starlette` is a direct dependency,** as a range. FastAPI already requires it, but does not re-export the `ClientDisconnect` that tells a body that broke off. It is the one addition to decision 0015's list.

**Two older records are carried out here.** As [decision 0011](0011-module-boundaries-with-tach.md) directs the first runtime dependency to do, `unused_external_dependencies` is now `"error"` in `tach.toml`. And `httpx2` is now an exact development pin, as [decision 0005](0005-httpx2-over-httpx.md) left to this work.

**Not built:** object storage, clearing out stored files, forgetting old hashes, sign-in, TLS, metrics, a low-disk answer, fairness between runs, and contract fixtures shared with Transect ([decision 0016](0016-pact-for-the-push-contract.md) leaves those open).

## Consequences

- Transect's client can be run end to end against a real service, and the maintainer can judge the storage direction with one in hand.
- One receiver owns one data directory. More than one replica needs another `FileStore` and `Ledger`.
- What is under `runs/` is not proof that a file was confirmed; its ledger row is. Whatever reads stored files later must go by the ledger.
- The disk fills until something clears it out. The ledger is never cleared, and grows by about 60 to 100 bytes for each file.
- The layout check is strict. A rule read wrongly from ticket 45 would answer `500` to a good file, which the client keeps and pushes for ever; the log names the rule.
- The two adversarial reviews that `AGENTS.md` asks for, by Codex and Antigravity, could not be run in the environment this was built in. Reviews by a second model in the same session stand in for them.
- Unverified: the container image with these dependencies, a memory-limited container, and power loss. The `fsync` calls and SQLite's `synchronous = FULL` are there, but no test would fail without them.
- To accept this record, the maintainer settles decision 0014's first question (the storage direction) and confirms or changes the numbers above.
