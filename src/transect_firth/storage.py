# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""One data directory: the file store and the ledger together, and what keeps them in step."""

import fcntl
import shutil
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

import anyio
import anyio.to_thread

from transect_firth.file_store import FileStore, LocalFileStore, StagedFile
from transect_firth.ledger import Ledger, SQLiteLedger, StoredFile

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from datetime import datetime
    from io import BufferedWriter
    from pathlib import Path

    from transect_firth.file_id import FileId


class DataDirectoryError(Exception):
    """The data directory cannot be used safely, so the receiver must not start."""


@dataclass(frozen=True, slots=True)
class Storage:
    """The two halves of what the receiver keeps: the files, and the record of them.

    `scratch` is an empty local directory for the layout check's temporary files.
    """

    files: FileStore
    ledger: Ledger
    scratch: Path

    async def keep(self, file_id: FileId, staged: StagedFile, received_at: datetime) -> None:
        """Store a staged file for good. Once this returns, the file may be confirmed.

        The caller must hold `file_id` to itself (one push of it at a time) and must have
        found no record of it in the ledger. The file gets its name first and its record
        second, and a cancellation waits for both, so a stop between the two leaves at
        most a file with no record, which was never confirmed. Nothing deletes such a file:
        that it has no record can also mean that an older ledger was restored.

        An `OSError` or a `LedgerError` means the file must not be confirmed. The next
        push of it is a first push again and may call this again: what the failed one
        left behind is replaced.
        """
        with anyio.CancelScope(shield=True):
            await self.files.publish(file_id, staged)
            await self.ledger.record(file_id, StoredFile(staged.sha256, staged.size, received_at))


@asynccontextmanager
async def open_storage(data_directory: Path) -> AsyncGenerator[Storage]:
    """Open a data directory on local disk, creating it if needed.

    What an earlier stop left in staging and in scratch is deleted. None of it was confirmed.

    Yields:
        The storage. No other receiver can open the directory until the context ends.

    Raises:
        DataDirectoryError: If another receiver holds the directory.
    """  # ruff: ignore[docstring-extraneous-exception]  _lock raises it in a worker thread
    files = LocalFileStore(data_directory)
    await files.create()
    lock = await anyio.to_thread.run_sync(_lock, data_directory / "lock")
    try:
        await files.clear_staging()
        scratch = data_directory / "scratch"
        await anyio.to_thread.run_sync(_empty_directory, scratch)
        async with SQLiteLedger.open(data_directory / "ledger.sqlite3") as ledger:
            yield Storage(files, ledger, scratch)
    finally:
        lock.close()


def _lock(path: Path) -> BufferedWriter:
    """Take the data directory's lock, which the kernel drops when the process ends.

    Returns:
        The open lock file. Closing it drops the lock.

    Raises:
        DataDirectoryError: If another process holds the lock.
    """
    file = path.open("ab")
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        file.close()
        msg = f"another receiver is using {path.parent}"
        raise DataDirectoryError(msg) from error
    return file


def _empty_directory(path: Path) -> None:
    """Make `path` an empty directory, dropping what a killed layout check left in it."""
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir()
