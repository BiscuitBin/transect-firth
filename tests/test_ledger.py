# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The SQLite ledger: what it keeps, across restarts, and how it fails."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import anyio
import pytest

from database_files import FILE_ID, OTHER_RUN
from transect_firth.file_id import MAX_FILE_NUMBER, FileId
from transect_firth.ledger import LedgerError, SQLiteLedger, StoredFile

if TYPE_CHECKING:
    from pathlib import Path

STORED = StoredFile(bytes(range(32)), 1234, datetime(2026, 12, 26, 1, 2, 3, 456789, tzinfo=UTC))


@pytest.mark.anyio
async def test_a_record_survives_a_restart(tmp_path: Path) -> None:
    """What was recorded is found by the next receiver, and nothing else is."""
    path = tmp_path / "ledger.sqlite3"
    last = FileId(OTHER_RUN, MAX_FILE_NUMBER)
    async with SQLiteLedger.open(path) as ledger:
        assert await ledger.find(FILE_ID) is None
        await ledger.record(FILE_ID, STORED)
        await ledger.record(last, STORED)

    async with SQLiteLedger.open(path) as ledger:
        assert await ledger.find(FILE_ID) == STORED
        assert await ledger.find(last) == STORED
        assert await ledger.find(FileId(FILE_ID.run_id, 2)) is None


@pytest.mark.anyio
async def test_the_ledger_is_in_wal_mode(tmp_path: Path) -> None:
    """The one durability setting that the file itself shows."""
    path = tmp_path / "ledger.sqlite3"
    async with SQLiteLedger.open(path):
        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)


@pytest.mark.anyio
async def test_a_file_without_its_hash_is_still_known(tmp_path: Path) -> None:
    """A forgotten hash is `None`; the file itself is not forgotten."""
    forgotten = StoredFile(None, STORED.size, STORED.received_at)
    async with SQLiteLedger.open(tmp_path / "ledger.sqlite3") as ledger:
        await ledger.record(FILE_ID, forgotten)
        assert await ledger.find(FILE_ID) == forgotten


@pytest.mark.anyio
async def test_a_file_is_recorded_once(tmp_path: Path) -> None:
    """A second record of one file fails and leaves the first as it was."""
    second = StoredFile(bytes(32), 1, STORED.received_at)
    async with SQLiteLedger.open(tmp_path / "ledger.sqlite3") as ledger:
        await ledger.record(FILE_ID, STORED)
        with pytest.raises(LedgerError, match="cannot record file 1 of run"):
            await ledger.record(FILE_ID, second)
        assert await ledger.find(FILE_ID) == STORED


@pytest.mark.anyio
async def test_records_made_at_once_are_all_kept(tmp_path: Path) -> None:
    """Concurrent pushes share the ledger's one connection."""
    file_ids = [FileId(FILE_ID.run_id, number) for number in range(1, 21)]
    async with SQLiteLedger.open(tmp_path / "ledger.sqlite3") as ledger:
        async with anyio.create_task_group() as tasks:
            for file_id in file_ids:
                tasks.start_soon(ledger.record, file_id, STORED)
        assert [await ledger.find(file_id) for file_id in file_ids] == [STORED] * 20


@pytest.mark.anyio
async def test_a_file_that_is_no_ledger_is_refused(tmp_path: Path) -> None:
    """Opening something else fails, and says which file."""
    path = tmp_path / "ledger.sqlite3"
    await anyio.Path(path).write_bytes(b"not a ledger" * 100)
    with pytest.raises(LedgerError, match=r"cannot open the ledger .*ledger\.sqlite3"):
        async with SQLiteLedger.open(path):
            pytest.fail("it opened")


@pytest.mark.anyio
async def test_a_newer_ledger_is_refused(tmp_path: Path) -> None:
    """A schema this receiver does not know is left alone."""
    path = tmp_path / "ledger.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA user_version = 2")
    with pytest.raises(LedgerError, match="schema version 2"):
        async with SQLiteLedger.open(path):
            pytest.fail("it opened")


@pytest.mark.anyio
async def test_a_damaged_ledger_reports_a_read_that_fails(tmp_path: Path) -> None:
    """A read that SQLite cannot do is an error, never "not stored"."""
    path = tmp_path / "ledger.sqlite3"
    async with SQLiteLedger.open(path) as ledger:
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("DROP TABLE stored_files")
        with pytest.raises(LedgerError, match="cannot read the ledger"):
            await ledger.find(FILE_ID)


@pytest.mark.parametrize("file_number", [0, -1, MAX_FILE_NUMBER + 1])
def test_a_file_number_outside_the_contract_is_refused(file_number: int) -> None:
    """A file number is a positive signed 64-bit integer."""
    with pytest.raises(ValueError, match="is not between 1 and"):
        FileId(FILE_ID.run_id, file_number)
