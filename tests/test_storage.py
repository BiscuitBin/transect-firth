# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The data directory: staging, storing, and what a restart keeps and clears."""

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import anyio
import anyio.lowlevel
import pytest

from database_files import FILE_ID, OTHER_RUN
from full_file_store import FullFileStore
from transect_firth.file_id import FileId
from transect_firth.ledger import LedgerError, StoredFile
from transect_firth.storage import DataDirectoryError, Storage, open_storage

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

RECEIVED_AT = datetime(2026, 12, 26, tzinfo=UTC)
PIECES = (b"a body ", b"", b"in pieces")
BODY = b"".join(PIECES)


async def _body(*pieces: bytes) -> AsyncGenerator[bytes]:
    for piece in pieces:
        await anyio.lowlevel.checkpoint()
        yield piece


def _files(root: Path) -> dict[str, bytes]:
    """Read every file the store holds under `root`, staging files included.

    Returns:
        The files' contents by path relative to `root`.
    """
    return {
        str(path.relative_to(root)): path.read_bytes()
        for folder in ("runs", "staging")
        for path in (root / folder).rglob("*")
        if path.is_file()
    }


def _stored_path(file_id: FileId) -> str:
    return f"runs/{file_id.run_id}/{file_id.file_number}.duckdb"


def _move_ledger(root: Path, to: Path) -> None:
    for path in root.glob("ledger.sqlite3*"):
        path.rename(to / path.name)


async def _keep(storage: Storage, file_id: FileId, *pieces: bytes) -> None:
    async with storage.files.stage(_body(*pieces)) as staged:
        await storage.keep(file_id, staged, RECEIVED_AT)


class _FailingLedger:
    """A `Ledger` with no records, whose disk is full."""

    @staticmethod
    async def find(file_id: FileId) -> StoredFile | None:
        """Know no file.

        Returns:
            `None`.
        """
        del file_id
        await anyio.lowlevel.checkpoint()
        return None

    @staticmethod
    async def record(file_id: FileId, stored: StoredFile) -> None:
        """Fail to record a file.

        Raises:
            LedgerError: Always.
        """
        await anyio.lowlevel.checkpoint()
        msg = f"no room for {file_id} {stored}"
        raise LedgerError(msg)


@pytest.mark.anyio
async def test_a_staged_file_holds_the_body_and_its_hash(tmp_path: Path) -> None:
    """Staging writes the pieces as received and leaves nothing behind."""
    async with open_storage(tmp_path / "data") as storage:
        async with storage.files.stage(_body(*PIECES)) as staged:
            assert staged.path.read_bytes() == BODY
            assert staged.sha256 == hashlib.sha256(BODY).digest()
            assert staged.size == len(BODY)
        assert _files(tmp_path / "data") == {}


@pytest.mark.anyio
async def test_a_body_that_breaks_off_leaves_nothing(tmp_path: Path) -> None:
    """The body's own error passes through, and the staging file is gone."""

    async def broken_body() -> AsyncGenerator[bytes]:
        async for piece in _body(b"the start"):
            yield piece
        msg = "the client went away"
        raise ConnectionError(msg)

    async with open_storage(tmp_path / "data") as storage:
        with pytest.raises(ConnectionError, match="the client went away"):
            async with storage.files.stage(broken_body()):
                pytest.fail("a broken body was staged")
        assert _files(tmp_path / "data") == {}


@pytest.mark.anyio
async def test_a_cancelled_push_leaves_nothing(tmp_path: Path) -> None:
    """A staging file is removed even when the push is cancelled."""
    async with open_storage(tmp_path / "data") as storage:
        with anyio.CancelScope() as scope:
            async with storage.files.stage(_body(BODY)):
                scope.cancel()
                await anyio.sleep_forever()
        assert _files(tmp_path / "data") == {}


@pytest.mark.anyio
async def test_a_kept_file_and_its_record_survive_a_restart(tmp_path: Path) -> None:
    """A kept file has its bytes, its name and its record, also after a restart."""
    root = tmp_path / "new" / "data"
    second = FileId(OTHER_RUN, 2)
    async with open_storage(root) as storage:
        await _keep(storage, FILE_ID, *PIECES)
        await _keep(storage, second, b"another")

    expected = {_stored_path(FILE_ID): BODY, _stored_path(second): b"another"}
    assert _files(root) == expected
    async with open_storage(root) as storage:
        assert _files(root) == expected
        assert await storage.ledger.find(FILE_ID) == StoredFile(
            hashlib.sha256(BODY).digest(), len(BODY), RECEIVED_AT
        )


@pytest.mark.anyio
async def test_a_cancellation_waits_for_the_file_and_its_record(tmp_path: Path) -> None:
    """Once a file is being kept, a cancelled push still keeps all of it."""
    async with open_storage(tmp_path / "data") as storage:
        with anyio.CancelScope() as scope:
            async with storage.files.stage(_body(BODY)) as staged:
                scope.cancel()
                await storage.keep(FILE_ID, staged, RECEIVED_AT)
        assert await storage.ledger.find(FILE_ID) is not None
        assert _files(tmp_path / "data") == {_stored_path(FILE_ID): BODY}


@pytest.mark.anyio
async def test_a_file_whose_record_failed_is_replaced_by_the_next_push(tmp_path: Path) -> None:
    """A file with no record does not stand in the way of the push that retries it."""
    root = tmp_path / "data"
    async with open_storage(root) as storage:
        failing = Storage(storage.files, _FailingLedger(), storage.scratch)
        with pytest.raises(LedgerError, match="no room"):
            await _keep(failing, FILE_ID, b"first attempt")
        assert await storage.ledger.find(FILE_ID) is None

        await _keep(storage, FILE_ID, BODY)

        assert _files(root) == {_stored_path(FILE_ID): BODY}
        assert await storage.ledger.find(FILE_ID) is not None


@pytest.mark.anyio
async def test_a_file_that_cannot_be_published_is_not_recorded(tmp_path: Path) -> None:
    """A record without its file would confirm a file that is not stored."""
    async with open_storage(tmp_path / "data") as storage:
        full = Storage(FullFileStore(storage.files), storage.ledger, storage.scratch)
        with pytest.raises(OSError, match="no room"):
            await _keep(full, FILE_ID, BODY)
        assert await storage.ledger.find(FILE_ID) is None
        assert _files(tmp_path / "data") == {}


@pytest.mark.anyio
async def test_a_start_clears_staging_and_scratch(tmp_path: Path) -> None:
    """What a killed receiver was working on goes; what it stored stays."""
    root = tmp_path / "data"
    async with open_storage(root) as storage:
        await _keep(storage, FILE_ID, BODY)
        await anyio.Path(storage.scratch / "spill").mkdir()
    await anyio.Path(root / "staging" / "left.tmp").write_bytes(b"half a bo")

    async with open_storage(root) as storage:
        assert _files(root) == {_stored_path(FILE_ID): BODY}
        assert list(storage.scratch.iterdir()) == []


@pytest.mark.anyio
async def test_a_start_never_deletes_a_file_under_its_name(tmp_path: Path) -> None:
    """With its ledger lost or too old, a receiver keeps files that it once confirmed."""
    root = tmp_path / "data"
    async with open_storage(root) as storage:
        await _keep(storage, FILE_ID, BODY)
    _move_ledger(root, tmp_path)

    async with open_storage(root) as storage:
        assert await storage.ledger.find(FILE_ID) is None
        assert _files(root) == {_stored_path(FILE_ID): BODY}


@pytest.mark.anyio
async def test_one_receiver_holds_a_data_directory(tmp_path: Path) -> None:
    """A second receiver fails to start, and may start once the first has stopped."""
    root = tmp_path / "data"
    async with open_storage(root) as storage, storage.files.stage(_body(BODY)) as staged:
        with pytest.raises(DataDirectoryError, match="another receiver is using"):
            async with open_storage(root):
                pytest.fail("two receivers share a data directory")
        assert staged.path.exists()
    async with open_storage(root):
        pass
