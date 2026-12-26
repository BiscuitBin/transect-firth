# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The record of stored files, and its implementation on SQLite.

The record outlives the files: a repeat is recognised from it even after the file itself
is cleared out, so nothing here ever deletes a row.
"""

import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Protocol, Self

import anyio
import anyio.to_thread

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from transect_firth.file_id import FileId

SCHEMA_VERSION = 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS stored_files (
    run_id BLOB NOT NULL CHECK (length(run_id) = 16),
    file_number INTEGER NOT NULL CHECK (file_number >= 1),
    sha256 BLOB CHECK (length(sha256) = 32),
    size INTEGER NOT NULL CHECK (size >= 0),
    received_at INTEGER NOT NULL,
    PRIMARY KEY (run_id, file_number)
) WITHOUT ROWID, STRICT
"""


class LedgerError(Exception):
    """The ledger could not be read or written."""


@dataclass(frozen=True, slots=True)
class StoredFile:
    """What the ledger keeps about one stored file.

    `sha256` is the hash of the body as received, or `None` once the receiver no longer
    holds it: the file is then still known to be stored. `received_at` has a time zone.
    """

    sha256: bytes | None
    size: int
    received_at: datetime


class Ledger(Protocol):
    """The record of which database files were stored. It never forgets one."""

    async def find(self, file_id: FileId) -> StoredFile | None:
        """Look a file up.

        Returns:
            The record of the file, or `None` if it was never stored.

        Raises:
            LedgerError: If the ledger cannot be read.
        """
        raise NotImplementedError

    async def record(self, file_id: FileId, stored: StoredFile) -> None:
        """Record, durably, that a file was stored.

        Raises:
            LedgerError: If the file is already recorded or the write failed. After a
                failed write the record may still turn out to exist, so the caller must
                neither confirm the file nor delete it.
        """
        raise NotImplementedError


class SQLiteLedger:
    """A `Ledger` in one SQLite database, on one connection.

    Every write is a single statement in SQLite's autocommit mode: it is a transaction of
    its own, flushed to the disk before it returns (`synchronous=FULL`), and a failed one
    is rolled back by SQLite, so the connection never reads a row it did not commit.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Wrap an open connection. Use `SQLiteLedger.open` instead."""
        self._connection = connection
        self._one_at_a_time = anyio.CapacityLimiter(1)

    @classmethod
    @asynccontextmanager
    async def open(cls, path: Path) -> AsyncGenerator[Self]:
        """Open the ledger at `path`, creating it if it does not exist.

        Yields:
            The open ledger, closed when the context ends.

        Raises:
            LedgerError: If the file is not a ledger this version can use.
        """  # ruff: ignore[docstring-extraneous-exception]  _connect raises it in a worker thread
        connection = await anyio.to_thread.run_sync(_connect, path)
        try:
            yield cls(connection)
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(connection.close)

    async def find(self, file_id: FileId) -> StoredFile | None:
        """Look a file up. See `Ledger.find`.

        Returns:
            The record of the file, or `None` if it was never stored.
        """
        return await anyio.to_thread.run_sync(
            partial(_find, self._connection, file_id), limiter=self._one_at_a_time
        )

    async def record(self, file_id: FileId, stored: StoredFile) -> None:
        """Record, durably, that a file was stored. See `Ledger.record`."""
        await anyio.to_thread.run_sync(
            partial(_record, self._connection, file_id, stored), limiter=self._one_at_a_time
        )


def _connect(path: Path) -> sqlite3.Connection:
    # One connection is used from anyio's worker threads, one at a time.
    connection = sqlite3.connect(path, autocommit=True, check_same_thread=False)
    try:
        _prepare(connection)
    except sqlite3.Error as error:
        connection.close()
        msg = f"cannot open the ledger {path}: {error}"
        raise LedgerError(msg) from error
    except LedgerError:
        connection.close()
        raise
    return connection


def _prepare(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA journal_mode = WAL")
    # NORMAL would let a power loss undo a committed row; a confirmed file must stay stored.
    connection.execute("PRAGMA synchronous = FULL")
    connection.execute("PRAGMA journal_size_limit = 67108864")
    connection.execute("PRAGMA temp_store = MEMORY")
    connection.execute("PRAGMA foreign_keys = ON")
    (version,) = connection.execute("PRAGMA user_version").fetchone()
    if version not in {0, SCHEMA_VERSION}:
        msg = f"the ledger has schema version {version}; this receiver knows {SCHEMA_VERSION}"
        raise LedgerError(msg)
    connection.execute(_CREATE_TABLE)
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _find(connection: sqlite3.Connection, file_id: FileId) -> StoredFile | None:
    try:
        row = connection.execute(
            "SELECT sha256, size, received_at FROM stored_files"
            " WHERE run_id = ? AND file_number = ?",
            (file_id.run_id.bytes, file_id.file_number),
        ).fetchone()
    except sqlite3.Error as error:
        msg = f"cannot read the ledger: {error}"
        raise LedgerError(msg) from error
    if row is None:
        return None
    sha256, size, received_at = row
    return StoredFile(sha256, size, _EPOCH + received_at * _MICROSECOND)


def _record(connection: sqlite3.Connection, file_id: FileId, stored: StoredFile) -> None:
    received_at = (stored.received_at - _EPOCH) // _MICROSECOND
    try:
        connection.execute(
            "INSERT INTO stored_files (run_id, file_number, sha256, size, received_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                file_id.run_id.bytes,
                file_id.file_number,
                stored.sha256,
                stored.size,
                received_at,
            ),
        )
    except sqlite3.Error as error:
        msg = f"cannot record file {file_id.file_number} of run {file_id.run_id}: {error}"
        raise LedgerError(msg) from error
