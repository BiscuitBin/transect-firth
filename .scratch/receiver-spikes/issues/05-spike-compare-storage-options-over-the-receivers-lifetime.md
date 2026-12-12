# 05: Spike: compare storage options over the receiver's lifetime

**Status:** done

**Blocked by:** 01 (Spike: an embeddable or host-managed S3-compatible store for uploads), 02 (Spike: the server stack)

**External precondition:** the maintainer's authorization for web research. Ask before starting if it hasn't been given.

**What to build:** Enough evidence for the maintainer to choose where pushed files are stored. Spike 01 recommended writing them straight to local disk ([decision 0014](../../../docs/decisions/0014-s3-compatible-store-for-uploads.md), [research](../research/01-an-s3-compatible-store-for-uploads.md)). It judged the options mostly on getting one file safely stored and confirmed. On 2026-12-11 the maintainer asked to explore further before choosing. The receiver is a long-running process, so the comparison must cover what each option leaves us to own over months: clearing out processed files, the record of stored files, crash recovery, capacity, backups and observability. It must also cover running an S3-compatible store as a sidecar container, and letting clients upload to the store themselves.

The spike delivers:

- a research file, `.scratch/receiver-spikes/research/05-storage-over-the-receivers-lifetime.md`;
- an update to decision 0014, which stays **Proposed** until the maintainer approves it;
- prototypes in `ai_tmp/` only.

**Constraints:** Do not depend on, copy from or install biscuit-games-tooling. No product code: nothing under `src/`, `tests/` or the project's dependencies changes. Throwaway code lives in `ai_tmp/` only and follows bootstrap 02's bans in its own code. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. An option that changes what Transect's client sends is a Transect-side decision for the maintainer, and the spike says so wherever one comes up.

## Fixed inputs

- **The push contract:** Transect `main` at `0902c4d7`, [ticket 45's "The request as chosen"](https://github.com/BiscuitBin/transect/blob/0902c4d7/.scratch/client-spec/issues/45-decide-the-file-layouts-types-and-constraints.md#L306-L323). The receiver keeps each file's SHA-256 beside its record that the file was stored, compares a repeat's hash (`200` if it matches, `422` if not), may forget old hashes, and never forgets that a file was stored.
- **The server stack:** FastAPI on Anycorn, with the DuckDB check in a one-shot child process reading a local staged file ([decision 0015](../../../docs/decisions/0015-server-stack-and-cli.md), Accepted).
- **The maintainer's answers so far** ([decision 0014's amendment](../../../docs/decisions/0014-s3-compatible-store-for-uploads.md)): producers are trusted on a private network, and an oversize push gets `413`. The production volume and macOS durability are not decided.

## What the maintainer's 2026-12-11 questions already found

Checked on 2026-12-11 against VersityGW v1.12.0 (`830eaa9e`), RustFS 1.0.7 (`03c8a173`), DuckDB 2.0.1 and pinned Kubernetes documentation. Re-verify each finding and cite it properly in the research file; these notes are leads, not sources.

- Every option needs a ledger of stored files (run id, file number, SHA-256) that outlives the files. Once a file is cleared out, neither a file-exists check nor S3's `If-None-Match: *` catches a late repeat.
- VersityGW v1.12.0 has no lifecycle rules (the API answers NotImplemented), no quotas and no disk-usage metrics. RustFS 1.0.7 runs lifecycle expiry by age, prefix or tag (at least 1 day, counted from the object's modification time), has bucket quotas, and exports capacity metrics over OpenTelemetry.
- A sidecar store in the receiver's pod can listen on `127.0.0.1` only, since containers in a pod share a network namespace. Leaving its port out of the Service does not block it, and NetworkPolicy cannot police traffic inside a pod. Native sidecars (beta in Kubernetes 1.29, GA in 1.33) start before the receiver and stop after it. The kubelet probes the pod IP, so a loopback-only store needs an exec probe. Each container has its own memory limit, whereas a child process shares the receiver's cgroup, and on cgroup v2 an out-of-memory kill takes every process in the container by default.
- VersityGW stores plain files, which the receiver could read (never write) through a shared read-only mount. RustFS stores shards and `xl.meta`, so it can be read only through S3.
- Both stores support presigned PUT and GET (SigV4, up to 7 days). VersityGW has root-only access by default, or IAM backends (internal, LDAP, Vault, S3 and others), bucket policies, and ACLs on buckets only. RustFS has users, groups, policies, service accounts and STS with OIDC, but no ACLs.
- DuckDB 2.0.1 cannot write a native `.duckdb` file to S3 (`ATTACH ... (READ_WRITE)` is not implemented), but can attach one read-only and query across stored files. The isolated check, with external access off, cannot read S3. DuckLake ingests only Parquet, so pushed files are rewritten wherever they land. httpfs statically links OpenSSL and libcurl.

## Questions

- [x] For each option, local disk, a VersityGW sidecar, a RustFS sidecar and external S3, say what we build and what the store provides for: the ledger (where it lives and how it is made durable), deciding when a file is processed and clearing it out, crash recovery, the SHA-256 comparison, capacity and disk-full behaviour, backups, observability, and sharing between several receiver replicas later.
- [x] Prototype the ledger and clearing-out for local disk, and for a RustFS sidecar (lifecycle expiry by tag, quota, metrics), and measure what you can: write path, repeat path, clearing out, and recovery after a kill. Run the sidecar in a local Kubernetes cluster if the sandbox allows, and say exactly what could not be run.
- [x] Validation timing for uploads through the receiver to an S3 store: compare running the DuckDB check on a local spool before the `201` (two writes) with confirming once S3 holds the bytes and checking afterwards with quarantine. The second lets the client delete a file that a check before `201` would have kept with a `500`, so it is a Transect-side contract change for the maintainer.
- [x] Client uploads: presigned URLs (spike 01's shape 2) and clients writing to S3 directly (shape 3). For each, set out the request flow, where the DuckDB check runs before the client deletes its copy, what Transect's client would need (TLS and its `openssl-sys` ban, S3 credentials), and how it squares with keeping the store private. These are Transect-side contract decisions for the maintainer.
- [x] Downstream reading: which option makes background processing and loading into DuckLake or Iceberg simplest, in the same pod and from elsewhere.
- [x] What each option needs from the production volume (`fsync`, hard links, extended attributes, UID 65532 with a read-only root), so the maintainer can answer 0014's volume question.

## Deliverables

- [x] Every claim cites a primary source, with its link and the date it was read. Anything not checked is marked "Unverified"
- [x] The research file compares the options on every question, with an ownership table and the prototype measurements
- [x] Decision 0014 is updated with a recommendation and the questions only the maintainer can answer, including any contract change for Transect
- [x] The research file lists the follow-up tickets the recommendation implies, without writing them

## Before hand-back

- [x] Rebase onto the current `main`, keeping every gate already there, then re-run `just check`
- [x] Request two adversarial reviews of the research file and the decision record: one from Codex (the Codex plugin's adversarial-review), and one from Antigravity (`agy`), read-only, on a scratch copy outside the worktree whose hashes are checked unchanged afterwards. If one cannot run (quota, refusal or error), use the other alone and say so in the hand-back, quoting the error. Ask the reviewers to open the cited sources and challenge each claim. Fix or rebut each finding, and list each with its verdict and its reviewer *(Hydrogen `gemini-4-hydrogen-xhigh` swarm review + orchestrator Codex round-1 review of `60e2475` + orchestrator Codex round-2 review of `6170a80`, all read-only on scratch copies with verified unchanged hashes; all 7 Hydrogen findings `H1`–`H7`, 11 Codex round-1 findings `C1`–`C11`, and 6 Codex round-2 findings `C2-1`–`C2-6` pasted verbatim and resolved with verdicts in PR #19)*
