# 0014: Object store for uploads (direct-to-disk MVP behind a store boundary)

## Status

Proposed

## Context

`transect-firth` is a first collector (the MVP collector) for Transect; its HTTP ingest role is the receiver ([terminology](../terminology.md)). Under [Transect ticket 40's fixed push contract](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md) (`BiscuitBin/transect` at `7937dd9`, read `2026-12-10`), Transect's client pushes one closed DuckDB database file per `POST <endpoint>/v1/runs/<run id>/files/<file number>` (`25 MiB` default close size, `30 s` default attempt budget, `2 s` default `final_push` window, plain HTTP, no redirects):

- `200 {"confirmed": true, "run_id": "<run id>", "file": <number>}` may be sent only after the whole file is safely stored; the client immediately deletes its local copy on confirmation.
- A repeat recognized by `(run_id, file_number)` stores nothing and confirms again without comparing bytes.
- `422 {"refused": true, ...}` is the only refusal (client deletes file and counts rows lost); `415` covers unknown `Content-Type` versions; `500` (never a refusal) covers files whose storage format the receiver cannot read or whose internal `transect.file.(run_id, file_number)` differs from the request.

[Spike 01 research](../../.scratch/receiver-spikes/research/01-an-s3-compatible-store-for-uploads.md) (conducted `2026-12-10`) evaluated the maintainer's `2026-12-08` idea of embedding or host-managing a small S3-compatible store under `anyio.open_process` across 18 candidates (VersityGW, Garage, SeaweedFS, MinIO, RustFS, Zenko CloudServer, s3proxy, `rclone serve s3`, Ceph RGW, moto, LocalStack, GoFakeS3, Adobe S3Mock, s3rver, and 2026 discoveries including VaultS3, PGSTY SILO, and `s3s-fs`), Python S3 clients under `anyio` on both `asyncio` and `trio`, multipart vs. single `PutObject`, three S3 integration shapes, and the direct-to-disk baseline, alongside live measurements of Baseline local disk, VersityGW `v1.12.0`, and RustFS `1.0.7`.

Key evidence shaping this proposal (all sources and measurements in [Spike 01 research](../../.scratch/receiver-spikes/research/01-an-s3-compatible-store-for-uploads.md), `2026-12-10`):

- **No multipart or multi-replica benefit from a local child S3 process:** At `25 MiB` (typical `0.5–6 MiB`, well below S3's `5 GB` single-`PutObject` ceiling), multipart uploads are strictly worse (`7` RTTs, `>=5 MiB` part buffering, delayed `If-None-Match` at `CompleteMultipartUpload`, orphan-part cleanup risk). An embedded single-node child S3 binary writes to the same local volume as Python, so it adds no horizontal multi-replica sharing.
- **High cost and sharp contract friction for a child S3 store:** Adding a supervised S3 binary adds `33.6–120.9 MiB` compressed (`72.9–371.4 MiB` uncompressed) binary weight to `transect-firth`'s `~26 MiB` Wolfi container image ([decision 0012](0012-container-image.md)), `36.5–132.2 MiB` idle RSS, a second process without rolling Wolfi APK CVE rebuilds (neither VersityGW nor RustFS has a Wolfi APK; SeaweedFS's public Wolfi `4.32-r0` APK is 6 months stale), and a conflict with ticket 40 `L474` synchronous DuckDB validation (`500` requires either double local-disk writes or deferring validation after `200` confirmation).
- **Direct POSIX disk writes meet every contract rule cleanly:** Streaming to a same-filesystem temp file, calling `os.fsync(file_fd)`, validating read-only in DuckDB, committing via atomic `os.link(tmp, final)` (`EEXIST` handles repeats without overwriting), unlinking the temp file, and calling `os.fsync(dir_fd)` completes `25 MiB` in `305.5 ms` (`asyncio`) / `330.8 ms` (`trio`) — ~`1%` of the `30 s` attempt budget — with `0 B` binary overhead, `0 MiB` extra idle RAM, and direct local DuckDB access for background processing.
- **Client contract preservation:** Presigned URLs (Shape 2) and direct-to-S3 pushes (Shape 3) both break ticket 40's fixed contract and expose any embedded store to every producer pod.

## Decision

- **Do not embed or host-manage an S3-compatible object store as a child process for the MVP collector.**
- **Store pushed database files directly on local POSIX disk (Baseline)** behind a small internal `FileStore` `Protocol`:
  - Check existing `(run_id, file_number)` fast-path (`stat`) for repeats without writing bytes;
  - Stream incoming bytes to a unique temp file on the same filesystem, verify `Content-Length`, flush with `os.fsync(file_fd)`, run pre-confirmation DuckDB checks (`500` on unreadable storage format or mismatched `transect.file`; `422` on refusal), commit atomically via `os.link(tmp, final)` (`FileExistsError` -> repeat confirmed without overwriting), remove the temp file, and flush enclosing directories with `os.fsync(dir_fd)` before returning `200 {"confirmed": true, ...}`;
  - Trigger Python background processing via an in-process `anyio` memory stream backed by durable on-disk reconciliation on the same volume (no external broker or S3 webhooks needed).
- **Keep Transect's ticket 40 push contract unchanged** (no presigned URLs, no direct-to-S3 client pushes, no multipart uploads for MVP; cap single push bodies `<= 5 GiB`).
- **Keep the future external-S3 path clean (Shape 1):** Because storage sits behind `FileStore`, a later multi-replica collector targeting an **external** S3-compatible service (AWS S3, GCS S3 interop, or cluster-operated Ceph RGW / VersityGW / RustFS / SeaweedFS) can add an `S3FileStore` implementation using **`httpx2` + pure-stdlib SigV4 (~90 LOC)** (`0.30 MiB` incremental pure-Python wheels, native `asyncio` + `trio`, single `PutObject` with `If-None-Match: *`, tested via `httpx2.MockTransport` per [decisions 0005](0005-httpx2-over-httpx.md), [0006](0006-structured-concurrency.md), and [0007](0007-test-doubles-and-monkeypatching.md)) without altering Transect's client contract.
- **Fallback ranking if the maintainer overrides this proposal and requires a host-managed local S3 child process in MVP:**
  1. **VersityGW `v1.12.0`** (`Apache-2.0`, `posix --fsync --object-lock-mode=local`, default `user.*` xattr metadata — never `--nometa` or `--sidecar`; requires `HeadObject` fast-path and `Expect: 100-continue` or `ReadError` fallback on `httpx2` `asyncio` repeats).
  2. **RustFS `1.0.7`** (`Apache-2.0`, `RUSTFS_DURABILITY_MODE=strict`, `--console-enable=false`, `RUSTFS_TARGET_STORE_DIR` on writable mount) if the target volume lacks `user.*` xattrs and the `~121 MiB` compressed / `~371 MiB` uncompressed binary and `132–185 MiB` RSS footprint are acceptable.

## Maintainer questions

Only the maintainer can settle these questions before accepting this record:

1. **MVP storage direction:** Approve **direct-to-disk Baseline behind `FileStore` `Protocol`** (no embedded S3 binary in the MVP image), or direct the MVP to embed **VersityGW** / **RustFS**, or target an **external cluster S3 store** from day one?
2. **DuckDB validation timing (potential Transect-side contract change if async):** Under Baseline local disk, synchronous pre-confirmation DuckDB inspection is cheap and satisfies [ticket 40 `L474`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md#L474) (`500` on unreadable storage format or mismatched `transect.file`). If an external or local S3 store (Shape 1) is adopted now or later, should `transect-firth` (a) spool to local temp disk first to keep synchronous `500`/`422` validation intact, or (b) confirm `200` as soon as raw bytes are durable in S3 and quarantine unreadable/mismatched files server-side (which changes ticket 40 `L474`'s client-retry expectation and requires a **Transect-side contract decision**)?
3. **Confirm no Transect client contract redesign:** Confirm rejecting Shape 2 (presigned URLs) and Shape 3 (direct-to-S3), avoiding any reopening of `BiscuitBin/transect` ticket 40 (multi-request state machine, redirect rules, S3 XML confirmation, producer S3 credentials, and Rust HTTP/TLS dependencies under `deny.toml`'s `openssl-sys` ban).
4. **Maximum push size ceiling (intersects Spike 02 and Transect):** Confirm omitting multipart uploads for MVP and enforcing a configurable push-size cap `<= 5 GiB` (noting that whether an oversize push answers `413` retry-forever or `422` refuse-and-drop is a **Transect-side contract question** owned by Spike 02).
5. **MVP volume assumptions:** Confirm the MVP deployment provides a local POSIX volume supporting `fsync(2)` and `link(2)` (e.g., local disk or Kubernetes `ReadWriteOnce` PVC on ext4/XFS/APFS) mounted writable for UID `65532:65532` alongside `readOnlyRootFilesystem: true`.

## Consequences

- **Small, simple MVP container and codebase:** `transect-firth`'s Wolfi container image stays near its `~26 MiB` baseline ([decision 0012](0012-container-image.md)) with zero extra binaries, zero child-process supervision, zero extra listening ports, and zero new runtime dependencies for storage.
- **Unblocks Spikes 02 and 03 immediately:** Spike 02 designs the ASGI server stack for streaming pushes to local disk (with backpressure and DuckDB inspection), and Spike 03 evaluates Pact against the unchanged ticket 40 push contract.
- **Testability and boundaries:** `LocalDiskFileStore` is exercised directly on temp directories and faked in HTTP route tests with a small hand-written in-memory `FileStore` fake ([decision 0007](0007-test-doubles-and-monkeypatching.md)) across both `asyncio` and `trio` ([decision 0006](0006-structured-concurrency.md)).
- **Trade-offs and revisit triggers:** Direct local disk ties stored files to one collector pod's volume until background processing ships/compacts them downstream. Revisit by adding `S3FileStore` (`httpx2` + pure-stdlib SigV4, Shape 1) when horizontal multi-replica collectors need shared raw-file landing in an external S3 store, or if downstream consumers read pushed `.duckdb` files directly from object storage; revisit multipart uploads only if real workloads require single database files above `5 GiB`.
- **Durability verification note:** In this sandbox, `strace` confirmed `fsync(2)` barriers and `SIGKILL` survival passed, but true hardware power-loss / `dm-flakey` fault injection remains **Unverified** and should be covered in a dedicated Linux storage-fault test if stronger assurance is needed later.
