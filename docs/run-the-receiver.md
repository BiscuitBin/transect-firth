# Run the receiver

`transect-firth serve` accepts the database files that Transect's client pushes, checks each one, keeps it on local disk and confirms it. It is the first receiver, built under [ticket 01](../.scratch/receiver/issues/01-build-the-first-receiver.md); [decision 0017](decisions/0017-first-receiver.md) says what it chose and what the maintainer has not approved.

## Start it

After `just initialize`, or with the package installed:

```sh
.venv/bin/transect-firth serve --data-dir /var/lib/transect-firth
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--data-dir` | none; required | Where files and the record of them are kept. It is created if it does not exist |
| `--host` | `127.0.0.1` | Address to listen on. `0.0.0.0` listens on every IPv4 interface |
| `--port` | `8080` | Port to listen on. `0` takes a free one, which the log names |
| `--max-file-size` | `268435456` (256 MiB) | Largest file to accept, in bytes |

It has no sign-in and no TLS, so give it an address that only your own producers can reach.

Point Transect's client at the address without a path, such as `http://127.0.0.1:8080`: the client adds `/v1/runs/<run id>/files/<file number>` itself.

`GET /healthz` answers `200 {"status": "ok"}` while the receiver accepts pushes. It checks nothing else.

## Push a file by hand

The file must be a closed database file whose inner run id and file number are those of the URL.

```sh
curl -T file.duckdb \
  -H 'Content-Type: application/vnd.transect.duckdb; version=1' \
  http://127.0.0.1:8080/v1/runs/0192f3a1-7c2e-7b10-9a41-5d2f8e6c0b17/files/1
```

## Read the answers

Each push is one line in the log on stderr, with its path and its status. A malformed request that the HTTP server itself rejects, such as a path that is not UTF-8, gets a bare `400` and no line. The checks run in this order, as [Transect's push contract](https://github.com/BiscuitBin/transect/blob/0902c4d7/.scratch/client-spec/issues/45-decide-the-file-layouts-types-and-constraints.md#L306-L323) asks:

| Status | Meaning | What the client does |
| --- | --- | --- |
| `404`, `405` | The path does not name a run id and a file number, or the method is not `PUT` | Keeps the file and tries again |
| `415` | The content type is not a format the receiver knows, or is given twice | Keeps the file and tries again |
| `503` | The same file is still being stored | Keeps the file and tries again |
| `411` | There is no `Content-Length` | Keeps the file and tries again |
| `200` | A repeat of a stored file, confirmed again | Deletes the file |
| `422` | A repeat whose bytes differ from the stored file: the only refusal | Deletes the file and counts its rows as lost |
| `400` | The body is not `Content-Length` bytes long | Keeps the file and tries again |
| `413` | A new file larger than `--max-file-size` | Keeps the file and tries again |
| `500` | The file is unreadable or breaks the layout, or could not be stored. The log says which and why | Keeps the file and tries again |
| `201` | The file is stored for the first time | Deletes the file |

A file that always gets `413` or `500` holds up the later files of its run ([BiscuitBin/transect#65](https://github.com/BiscuitBin/transect/issues/65)), so look into those lines. Raising `--max-file-size` and starting again is enough for a `413`, as long as the machine can still store such a file in the 30 seconds the client gives a push, 25 of them for the check. A check that takes longer gets `500` every time.

## See what is stored

| Path in the data directory | What it holds |
| --- | --- |
| `runs/<run id>/<file number>.duckdb` | Each stored file, byte for byte as it was pushed. A file here with no row in the ledger was not confirmed, unless the ledger was lost or replaced; the next push of it replaces it |
| `ledger.sqlite3` (and its `-wal` and `-shm`) | One row for each file ever stored: run id, file number, SHA-256, size and time. A repeat is recognised from it |
| `staging/` | Bodies still arriving or being checked |
| `scratch/` | What the layout check spills to disk |
| `lock` | Held while a receiver runs. Two receivers cannot share a data directory |

Open a stored file read-only:

```sh
.venv/bin/python -c '
import duckdb, sys
with duckdb.connect(sys.argv[1], read_only=True) as file:
    print(file.sql("FROM transect.producers"))
    print(file.sql("FROM transect.tables"))
' /var/lib/transect-firth/runs/0192f3a1-7c2e-7b10-9a41-5d2f8e6c0b17/1.duckdb
```

List the ledger, also while the receiver runs:

```sh
.venv/bin/python -c '
import sqlite3, sys, uuid
ledger = sqlite3.connect(sys.argv[1])
for run_id, *rest in ledger.execute(
    "SELECT run_id, file_number, size, datetime(received_at / 1000000, \"unixepoch\")"
    " FROM stored_files ORDER BY received_at"
):
    print(uuid.UUID(bytes=run_id), *rest)
' /var/lib/transect-firth/ledger.sqlite3
```

## Stop and start it

SIGTERM and SIGINT (Ctrl+C) stop it. It takes no new connection, gives pushes under way up to 20 seconds to finish, and exits 0. A push cut off by the stop, or by a crash, was never confirmed, so the client pushes it again.

A start first empties `staging/` and `scratch/`. It never deletes a file under `runs/`. It exits 1 with a one-line reason if the address is taken or if another receiver holds the data directory.

- **Never delete or replace `ledger.sqlite3`,** and never copy it without its `-wal`. A receiver that has lost a file's row takes a repeat of it for a first push, and stores it again over the old one.
- **Back up the whole data directory,** with the receiver stopped or from one snapshot of the file system. After restoring an older copy, files confirmed since then are gone, and their clients have deleted them.
- **Watch the disk.** Nothing clears stored files out, and there is no early answer for a disk that is nearly full: a push that does not fit gets `500`.

## In a container

The [container image](decisions/0012-container-image.md) has `transect-firth` as its entry point. Its root file system can be read-only, and it runs as user 65532, who must be able to write to the data directory. Mount a volume for it and listen on every interface: `serve --data-dir /data --host 0.0.0.0`. This has not been tried: the image has not been built since the receiver was added.
