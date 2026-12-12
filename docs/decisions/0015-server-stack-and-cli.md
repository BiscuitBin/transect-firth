# 0015: HTTP server stack and command-line framework

## Status

Accepted (2026-12-11). The maintainer answered spike 02's questions on 2026-12-11. Those answers, and Transect's push contract as of `BiscuitBin/transect` `main` at `0902c4d7`, replace the Proposed text that spike 02 handed back.

## Context

`transect-firth` is a first collector (the MVP collector) for Transect; its HTTP ingest role is the receiver ([terminology](../terminology.md)). The maintainer set the contract baseline to Transect `main` at `0902c4d7`, which merged tickets 43 and 45 after spike 02 was written against ticket 40 at `7937dd9`. Under [ticket 45's request](https://github.com/BiscuitBin/transect/blob/0902c4d7/.scratch/client-spec/issues/45-decide-the-file-layouts-types-and-constraints.md#L306-L323) (read `2026-12-11`):

- Transect's client sends each closed DuckDB file whole with `PUT <endpoint>/v1/runs/<run id>/files/<file number>`, `Content-Type: application/vnd.transect.duckdb; version=1` and `Content-Length`. The run id is a lower-case hyphenated UUID and the file number is decimal.
- A first store answers `201 {"confirmed": true, "run_id": "<run id>", "file": <number>}` only after the whole file is safely stored. The receiver keeps the SHA-256 of the body as received, beside its record that the file was stored.
- A repeat (same run id and file number) stores nothing and hashes the body. A matching hash answers `200` with the same body. A different hash answers `422 {"refused": true, "run_id": ..., "file": ..., "reason": "the repeat's bytes differ from the stored file"}`. A receiver may forget old hashes but never forgets that a file was stored; a repeat whose hash it no longer holds gets `200` without comparing.
- `422` with `{"refused": true, ...}` for the file just sent is the only refusal: the client deletes the file and counts its rows as lost. Any other answer is an ordinary failure that the client retries, including a `422` without that body, `415` for an unknown format, and `500` for an unreadable file, a mismatched inner run id or file number, broken producer data (ticket 43) or a broken layout rule (ticket 45). The `500` checks apply only to a file not yet stored.
- The client reads at most `64 KiB` of a response, ignores unknown keys and follows no redirect. One attempt has `30 s` by default.

[Spike 02's research](../../.scratch/receiver-spikes/research/02-the-server-stack.md) compared frameworks (Starlette, Litestar, FastAPI, raw ASGI), servers (Anycorn, Hypercorn, Uvicorn, Granian), command-line frameworks (argparse, Typer), the anyio APIs for running DuckDB, and in-process testing through `httpx2`. It recommended Starlette and argparse. The maintainer chose FastAPI and Typer instead. Storage itself is still open in [decision 0014](0014-s3-compatible-store-for-uploads.md); the choices below hold for every storage option it considers.

## Decision

- **HTTP framework: FastAPI** (`fastapi`, `0.167.0` evaluated; source at [`db70c3c1`](https://github.com/fastapi/fastapi/tree/db70c3c1a3369c2a0ae26ceb92239abaf305e17b)). FastAPI runs on Starlette and anyio. The push route must follow these rules:
  - Read the body only through `request.stream()`. Never declare it as a Pydantic `Body(...)` parameter, which reads the whole body into memory ([`routing.py#L478`](https://github.com/fastapi/fastapi/blob/db70c3c1a3369c2a0ae26ceb92239abaf305e17b/fastapi/routing.py#L478)).
  - Turn off the automatic `/openapi.json`, `/docs` and `/redoc` routes ([`applications.py#L1149-L1201`](https://github.com/fastapi/fastapi/blob/db70c3c1a3369c2a0ae26ceb92239abaf305e17b/fastapi/applications.py#L1149-L1201)) and slash redirects. Do not enable Starlette's request body limit middleware, whose fixed `413` would override the early `415` and repeat answers; enforce the size cap in the route, after repeat recognition.
  - FastAPI answers a request it cannot validate with `422 {"detail": ...}` ([`exception_handlers.py#L20-L26`](https://github.com/fastapi/fastapi/blob/db70c3c1a3369c2a0ae26ceb92239abaf305e17b/fastapi/exception_handlers.py#L20-L26)). Under Transect's contract that is an ordinary failure, not a refusal, because it lacks `"refused": true` and the run id and file number. The receiver's own refusal always carries the full refusal body. Spike 02 called the automatic `422` a collision with the refusal; that was wrong. Still, the route validates the run id and file number itself, so a malformed path gets a deliberate answer.
  - FastAPI wraps the app's lifespan with OpenTelemetry hooks that use `threading.RLock` and `atexit` ([`telemetry/_runtime.py#L1-L44`](https://github.com/fastapi/fastapi/blob/db70c3c1a3369c2a0ae26ceb92239abaf305e17b/fastapi/telemetry/_runtime.py#L1-L44)). They live in FastAPI, not in this repo's code, so [decision 0006](0006-structured-concurrency.md)'s import bans are not broken. The skeleton ticket checks that the app's background work still runs in task groups the app owns.
  - Cost noted by spike 02: `+8` distributions and about `2.9 MiB` of wheels over Starlette alone, including the Rust-built `pydantic-core` and `opentelemetry-api`. Typer needs `pydantic` too, so the two share it.
- **File number:** accept any positive ASCII decimal spelling and normalise it, so `/files/01` is file `1` for storage, the DuckDB check and the reply.
- **Oversize push: `413`**, an ordinary failure. The client keeps the file and retries; a cap set too low can be raised without losing data, and at the client's disk limit the oldest unfinished file is deleted and counted as lost ([ticket 40 L492-L493](https://github.com/BiscuitBin/transect/blob/0902c4d7/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md#L492-L493)). A repeat of a stored file is recognised before the size check. The maintainer asked Transect to consider options for the head-of-line blocking this causes: [BiscuitBin/transect#65](https://github.com/BiscuitBin/transect/issues/65).
- **ASGI server: Anycorn** (`>=0.20.1`). It runs on both asyncio and trio through one anyio API, and on shutdown it waits for in-flight request cleanup before lifespan shutdown (spike 02 reproduced Hypercorn `#308` and Uvicorn's early lifespan shutdown). Its upstream is small (`22` stars) and had no Python 3.15 classifier or CI job when evaluated.
  - Set Anycorn's socket `read_timeout` at or above the attempt budget (`>= 30 s`). A shorter idle timeout closes a paused repeat before it can get its answer ([`tcp_server.py#L162-L179`](https://github.com/davidbrochart/anycorn/blob/99a0630076ce1606b2ebe7c610facdf6bc281d7e/src/anycorn/tcp_server.py#L162-L179)).
  - Drain a repeat's body to the end within the attempt budget, with no disk writes, while hashing it for the SHA-256 comparison. Drain early error answers (`415`, `404`, `400`, `413`) up to a bound (`64 MiB`, `15 s`) before replying (RFC 9112 section 9.6), so the client reads the answer instead of a TCP reset.
  - Register `anyio.open_signal_receiver(SIGTERM, SIGINT)` in the command-line entry point and drive Anycorn's `shutdown_trigger`, with a `graceful_timeout` inside Kubernetes' termination grace period.
- **Trio ships in the image:** declare `anyio[trio]` as a runtime dependency, so the receiver can run on the trio backend in production. Code under `src/` still never imports `trio` directly.
- **Command line: Typer**, within `alliumpy`'s `typer>=0.29.2,<0.30` while `alliumpy` is a development dependency ([`alliumpy` pyproject](https://github.com/BiscuitBin/alliumpy/blob/6c7310901a6e9669148f6b14eaa7b4c47e6c0066/crates/alliumpy/pyproject.toml#L21)). Typer `0.29` requires `pydantic`, `rich`, `pygments` and `shellingham` ([`pyproject.toml#L36-L42`](https://github.com/fastapi/typer/blob/a9179507924aa0095813d6197b891121d05ed74f/pyproject.toml#L36-L42)). Spike 02 measured slower `--version` and `--help` start-up with Typer (about `395 ms` against `70-76 ms`).
- **DuckDB check: a one-shot child process** started with `anyio.open_process`, with bounded readers for its output (`16 KiB` each), an `anyio.CapacityLimiter`, an `anyio.fail_after` timeout, its own process group (killed only if it has not exited), and in-child `RLIMIT_AS` plus DuckDB `memory_limit`, behind a `DuckDBValidator` protocol. It reads only the local staged file, with external access off. Whether the receiver survives a validator running out of memory inside a memory-limited container is Unverified.
- **In-process tests:** `httpx2`'s `ASGITransport` with a small anyio lifespan helper in `tests/`, on both asyncio and trio, with no real socket.

## Maintainer answers (2026-12-11)

1. Oversize push: `413`, with BiscuitBin/transect#65 filed on head-of-line blocking.
2. Server: Anycorn.
3. Trio in the image: yes, as `anyio[trio]`.
4. File-number spelling: normalise.
5. Framework: FastAPI, over spike 02's Starlette recommendation.
6. Command line: Typer, over spike 02's argparse recommendation.
7. Storage: still open in decision 0014 and receiver spike 05. The stack above holds for every option there.

## Consequences

- The skeleton ticket adds `fastapi`, `anycorn`, `anyio[trio]`, `typer` and `duckdb` as runtime dependency ranges, and turns on `tach`'s `unused_external_dependencies` rule with the first of them ([decision 0011](0011-module-boundaries-with-tach.md)). It also updates the zero-runtime-dependency checks in `tests/test_api.py`, `scripts/wheel_smoke.py` and `scripts/container_image.py`.
- The image grows by FastAPI's and Typer's dependencies (including `pydantic-core`), trio, Anycorn's `rich-click`, and `duckdb`, against spike 02's smaller Starlette and argparse stack.
- The route owns its answers: `201` and `200` with the confirmation body, `422` only with the refusal body, `415`, `413` and `500` as ordinary failures. FastAPI's automatic `422 {"detail": ...}` stays an ordinary failure under the contract.
- Revisit Anycorn if its upstream stalls or Python 3.15 problems appear without fixes. Revisit the one-shot validator if spawning a process per push becomes a throughput limit.
- Spike 02's measurements came from its Starlette prototype (median `496 ms` asyncio and `550 ms` trio for a `25.5 MiB` push through Anycorn, the DuckDB check and local disk). FastAPI adds a layer over Starlette that was not measured.
