# 01: Spike: an embeddable or host-managed S3-compatible store for uploads

**Status:** ready-for-agent

**Blocked by:** bootstrap 03 (Agent and contributor guide, terminology, decision records)

**External precondition:** the maintainer's authorization for web research. Ask before starting if it hasn't been given.

**What to build:** A recommendation, with evidence, on whether the receiver should hand the bytes of a push to a small S3-compatible object store, and if so which one. The maintainer's idea, 2026-12-08: a store small enough to embed, or one a Python host can start and supervise, takes the large or multipart uploads, while Python handles the main API and the background processing. Named starting points: VersityGW, Garage and SeaweedFS. The spike finds others.

The spike delivers:

- a research file, `.scratch/receiver-spikes/research/01-an-s3-compatible-store-for-uploads.md`;
- a **Proposed** decision record in the decisions folder. It adopts nothing until the maintainer approves it;
- a measured prototype of the top one or two candidates, in `ai_tmp/` only.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No product code: nothing under `src/`, `tests/` or the project's dependencies changes. Throwaway code lives in `ai_tmp/` only, and nothing started there is left running. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

## The push contract (a fixed input)

Transect ticket 40's hand-back (`BiscuitBin/transect` at `7937dd9`, `.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md`) fixes what transect's client sends. Read it in full; in short:

- **The request.** `POST <endpoint>/v1/runs/<run id>/files/<file number>`, with one closed DuckDB file as the body, its `Content-Length`, and `Content-Type: application/vnd.transect.duckdb; version=1`. The run id is a lower-case UUID with hyphens. File numbers are decimal, start at 1 and can have gaps. Plain HTTP, with no encryption and no sign-in in the MVP.
- **Size.** By default a file is closed after 5 minutes or at 25 MiB (file and log together), whichever comes first. Both limits are configurable.
- **Confirmation.** 200 with `{"confirmed": true, "run_id": "<run id>", "file": <number>}`, only after the receiver has safely stored the whole file. Nothing else confirms.
- **A repeat.** Recognised by run id and file number. The receiver stores nothing and confirms again. It does not compare the bytes.
- **A refusal.** Only 422 with `{"refused": true, "run_id": "<run id>", "file": <number>, "reason": "<text>"}`. The client deletes the file and counts its rows as lost.
- **What must not be refused.** A file in a storage format the receiver cannot read, or whose run id or file number inside differs from the request's, gets 500, so nothing is deleted. An unknown `Content-Type` version gets 415.
- **Every other answer is an ordinary failure.** The client keeps the file and retries, waiting a random time under a limit that doubles from 1 second to 60, and never gives up.
- **Client limits.** By default one whole attempt has 30 seconds. Each client process makes one push at a time. The client reads the status and at most 64 KiB of the body, and follows no redirect.

An option that changes what transect's client sends is a transect-side decision for the maintainer, and the spike says so wherever one comes up.

## Candidates

VersityGW, Garage and SeaweedFS, plus others the spike finds. Examples worth checking:

- MinIO, checking its current licence and maintenance status;
- RustFS, Zenko CloudServer, s3proxy and `rclone serve s3`;
- Ceph RGW, as the heavy baseline;
- moto, LocalStack and GoFakeS3, as test-only stores.

## Criteria

- [ ] For each candidate: licence, binary and memory footprint, and platforms (macOS arm64, glibc Linux x86_64 and aarch64, and Wolfi, ticket 13's base)
- [ ] Whether a Python host can run it as a supervised child under `anyio.open_process`: start-up time, readiness check, configuration without a separate deployment, clean shutdown on a signal, and state it leaves behind
- [ ] What it does for the contract:
  - `PutObject` and multipart uploads, and whether multipart matters at the default 25 MiB;
  - conditional writes (`If-None-Match: *`) or another way to make a repeat by run id and file number store nothing;
  - checksums on upload;
  - durability: whether a successful write has been flushed to disk (fsync), so that "confirmed only after it is stored safely" holds after a crash.
- [ ] Events or notifications that can start Python background processing (for example opening the DuckDB file), and how they are delivered
- [ ] A Python client that works under anyio on both backends, without the banned modules in this repo's code. Options to weigh: boto3 through `anyio.to_thread`, obstore, and SigV4 over httpx2. aiobotocore is believed to be asyncio-only; verify it
- [ ] Fit with ticket 40, comparing three shapes:
  - the receiver proxies the body into the store, and the contract is unchanged;
  - presigned URLs: the client asks the receiver, then writes to the store. This changes the contract (two requests, and the client follows no redirect);
  - the client writes to S3 directly. This changes the contract too.

  For each, say what "stored safely" means and when the 200 can be sent.
- [ ] The prototype measures, for the top one or two: start-up time, idle and loaded memory, time to store and confirm a 25 MiB file within the 30-second attempt, a repeat storing nothing, and whether a write confirmed just before a hard kill survives it

## Deliverables

- [ ] Every claim cites a primary source, with its link and the date it was read. Anything not checked is marked "Unverified"
- [ ] The research file compares the candidates on every criterion, and ranks them, with "do not use a store; write files to disk" as a baseline option
- [ ] The Proposed decision record names the recommendation, and lists the questions only the maintainer can answer, including any contract change for transect
- [ ] The research file lists the follow-up tickets the recommendation implies, without writing them

## Before hand-back

- [ ] Rebase onto the current `main`, keeping every gate already there, then re-run `just check`
- [ ] Request two adversarial reviews of the research file and the decision record: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Ask the reviewers to open the cited sources and challenge each claim. Fix or rebut each finding, and list each with its verdict and its reviewer
