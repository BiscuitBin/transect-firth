# Terminology

`transect-firth` adopts [Transect](https://github.com/BiscuitBin/transect)'s domain vocabulary for names in code, documentation, and (once implemented) the HTTP API.

Upstream source of truth: `BiscuitBin/transect` at commit `7937dd9` (`7937dd912b361bfd509d9b732d189fcbc9136566`) for the glossary terms, and at `0902c4d7` for the push contract, which ticket 45 changed there (the maintainer moved the contract baseline on 2026-12-11). When this page and Transect's vocabulary disagree, Transect's vocabulary wins and this page is updated together with its recorded commit.

## Terms from Transect's glossary

Source: [`docs/project/glossary.md`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/docs/project/glossary.md) at `7937dd9`.

| Term | Meaning | Source |
| --- | --- | --- |
| **Run** | One establish of Transect's client (identified by its run id). | [`glossary.md#L41`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/docs/project/glossary.md#L41) |
| **Database file** | One local DuckDB file in a run's location: open while the data writer stores into it, closed on age or size, which seals it for pushing, and deleted whole once confirmed, refused, unreadable, empty, or removed at a disk limit. | [`glossary.md#L45`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/docs/project/glossary.md#L45) |
| **Hand-over** | What a collector is pushed: one closed database file over HTTP, carrying its format version, run id, file number, definitions of the tables with rows in it, and those rows. | [`glossary.md#L52`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/docs/project/glossary.md#L52) |
| **Endpoint** | The HTTP address of the collector a production establish names. | [`glossary.md#L40`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/docs/project/glossary.md#L40) |
| **Collector** | The service that is handed stored rows. It is outside `BiscuitBin/transect`. | [`glossary.md#L51`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/docs/project/glossary.md#L51) |

## Terms from ticket 40's hand-back

Transect's `docs/project/glossary.md` does not yet list these terms; they are defined in ticket 40's hand-back, with the push and confirmation as ticket 45 changed them at `0902c4d7` ([`.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md) at `7937dd9`).

| Term | Meaning | Source |
| --- | --- | --- |
| **Run id** | A lower-case UUID with hyphens that identifies one run; carried in the push URL (`/v1/runs/<run id>/files/<file number>`) and in `transect.file.run_id`. | [`ticket 40#L461-L464`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md#L461-L464) |
| **File number** | A decimal integer starting at `1` (gaps allowed) identifying a closed database file within a run; carried in the push URL and in `transect.file.file_number`. Together with the run id, it identifies repeats. | [`ticket 40#L461-L464`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md#L461-L464), [`#L484`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md#L484) |
| **Push** | Sending one closed database file as the body of `PUT <endpoint>/v1/runs/<run id>/files/<file number>` over plain HTTP with `Content-Length` and `Content-Type: application/vnd.transect.duckdb; version=1`. | [`ticket 45#L308-L309`](https://github.com/BiscuitBin/transect/blob/0902c4d7/.scratch/client-spec/issues/45-decide-the-file-layouts-types-and-constraints.md#L308-L309) |
| **Confirmation** | An HTTP `201` (first store) or `200` (repeat) response with `{"confirmed": true, "run_id": "<run id>", "file": <number>}`, sent only after the receiver has safely stored the whole file. A repeat stores nothing; its SHA-256 must match the stored file's, unless the receiver no longer holds that hash. Nothing else confirms. | [`ticket 45#L310-L317`](https://github.com/BiscuitBin/transect/blob/0902c4d7/.scratch/client-spec/issues/45-decide-the-file-layouts-types-and-constraints.md#L310-L317) |
| **Refusal** | An HTTP `422` response with `{"refused": true, "run_id": "<run id>", "file": <number>, "reason": "<text>"}`, signaling that the receiver will never accept that file. The client deletes the file and counts its rows as lost. Every other non-confirmation answer (including `415` for an unknown format version and `500` for an unreadable storage format or mismatched run id/file number) is an ordinary failure, never a refusal. | [`ticket 40#L461`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md#L461), [`#L474`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md#L474), [`#L488-L494`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md#L488-L494) |

## Receiver vs. collector

Transect's sources at `7937dd9` use both **collector** and **receiver**:

- **Glossary** ([`docs/project/glossary.md#L40`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/docs/project/glossary.md#L40), [`#L51`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/docs/project/glossary.md#L51)):
  - Collector: "The service that is handed stored rows. It is outside this repository."
  - Endpoint: "The HTTP address of the collector a production establish names."
- **Ticket 40's hand-back** ([`.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md#L476-L484`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/issues/40-decide-the-hand-over-and-the-test-receiver.md#L476-L484)):
  - Heading: "The receiver's address."
  - Endpoint rule: "A production establish names the receiver's `endpoint`."
  - Confirmation rule: "The receiver answers 200 with `{"confirmed": true, "run_id": "<run id>", "file": <number>}`, only after it has safely stored the whole file."
- **Client-spec context** ([`.scratch/client-spec/CONTEXT.md#L32`](https://github.com/BiscuitBin/transect/blob/7937dd912b361bfd509d9b732d189fcbc9136566/.scratch/client-spec/CONTEXT.md#L32), quoting the maintainer's 2026-12-07 note):
  - "The MVP is done when rows are stored locally, pushed to a minimal test receiver and confirmed by it. A real collector and object storage come later."

**Relationship (decided by the maintainer, 2026-12-09):** `transect-firth` is **a first collector** — the MVP collector for Transect. **Receiver** names its HTTP ingest role (the endpoint Transect's client pushes closed database files to). It is expected to grow into, or be replaced by, the full collector that Transect's `CONTEXT.md` says comes later.

## Words to avoid

Use Transect's term rather than generic HTTP or storage synonyms in code, documentation, tickets, and APIs:

| Avoid | Use instead | Reason |
| --- | --- | --- |
| "upload" | **Push** | "Upload" is reserved for an object-store operation (see receiver spike 01). |
| "ack", "acknowledgement" | **Confirmation** | Matches Transect's push contract (`{"confirmed": true, ...}`). |
| "reject" | **Refusal** | Transect already uses `rejected_queue_full` for a different (client-side queue) outcome. |
| "session" | **Run** | Matches Transect's glossary (`Run` = one establish, identified by `run id`). |
| "chunk", "batch", "segment" | **Database file** | A push transfers one closed DuckDB database file whole; "batch" already refers to client-side storage batches in Transect. |
