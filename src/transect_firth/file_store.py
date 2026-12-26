# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Where pushed database files are kept, and the implementation on a local disk."""

import hashlib
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

import anyio
import anyio.to_thread

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterable
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from transect_firth.file_id import FileId

_FILE_SUFFIX = ".duckdb"


@dataclass(frozen=True, slots=True)
class StagedFile:
    """A body that was read to its end and flushed to the disk, but is not yet stored.

    `sha256` and `size` are of the bytes as received. `path` is a local file, for the
    layout check to read; it must not be written to.
    """

    path: Path
    sha256: bytes
    size: int


class FileStore(Protocol):
    """Keeps database files. It knows bytes and names, not what the files hold."""

    def stage(self, pieces: AsyncIterable[bytes]) -> AbstractAsyncContextManager[StagedFile]:
        """Write a body to a staging file as it arrives, hashing it on the way.

        An error raised by `pieces`, such as a client that went away, passes through. The
        staging file is gone when the context ends, however it ends.

        Returns:
            A context manager that gives the staged file.
        """
        raise NotImplementedError

    async def publish(self, file_id: FileId, staged: StagedFile) -> None:
        """Move a staged file to its final name, durably.

        The caller must hold `file_id` to itself and must have found no record of it in
        the ledger. A file already under that name is then left over from a push that was
        never confirmed, and is replaced.

        Raises:
            OSError: If the disk failed. The file may or may not be under its name.
        """
        raise NotImplementedError

    async def clear_staging(self) -> None:
        """Delete every staging file. Only for a start, before any push is taken."""
        raise NotImplementedError


class LocalFileStore:
    """A `FileStore` on one local file system.

    Files are `runs/<run id>/<file number>.duckdb` under the root, and staging files are
    in `staging/`, on the same file system so that a rename can publish them.
    """

    def __init__(self, root: Path) -> None:
        """Use the store at `root`. `create` makes its directories."""
        self._root = root
        self._staging = root / "staging"
        self._runs = root / "runs"

    async def create(self) -> None:
        """Create the store's directories, durably, if they do not exist."""
        await anyio.to_thread.run_sync(self._create)

    @asynccontextmanager
    async def stage(self, pieces: AsyncIterable[bytes]) -> AsyncGenerator[StagedFile]:
        """Write a body to a staging file as it arrives. See `FileStore.stage`.

        Yields:
            The staged file.
        """
        path = self._staging / f"{uuid4()}.tmp"
        try:
            writer = await anyio.to_thread.run_sync(_StagingWriter, path)
            try:
                async for piece in pieces:
                    await anyio.to_thread.run_sync(writer.write, piece)
                staged = await anyio.to_thread.run_sync(writer.finish)
            finally:
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(writer.close)
            yield staged
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(partial(path.unlink, missing_ok=True))

    async def publish(self, file_id: FileId, staged: StagedFile) -> None:
        """Move a staged file to its final name, durably. See `FileStore.publish`."""
        await anyio.to_thread.run_sync(self._publish, file_id, staged.path)

    async def clear_staging(self) -> None:
        """Delete every staging file. See `FileStore.clear_staging`."""
        await anyio.to_thread.run_sync(self._clear_staging)

    def path_of(self, file_id: FileId) -> Path:
        """Name the file a published `file_id` is kept in.

        Returns:
            Its path, whether or not the file exists.
        """
        return self._runs / str(file_id.run_id) / f"{file_id.file_number}{_FILE_SUFFIX}"

    def _create(self) -> None:
        _make_directory(self._staging)
        _make_directory(self._runs)

    def _publish(self, file_id: FileId, staged: Path) -> None:
        final = self.path_of(file_id)
        final.parent.mkdir(exist_ok=True)
        # Atomic, so no moment has half a file, also where an unconfirmed push left one.
        staged.replace(final)
        for directory in (final.parent, self._runs, self._root):
            _sync_directory(directory)

    def _clear_staging(self) -> None:
        for path in self._staging.iterdir():
            path.unlink()


class _StagingWriter:
    """The blocking half of `LocalFileStore.stage`: one staging file being written."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._file = path.open("xb")
        self._hash = hashlib.sha256()
        self._size = 0

    def write(self, piece: bytes) -> None:
        self._file.write(piece)
        self._hash.update(piece)
        self._size += len(piece)

    def finish(self) -> StagedFile:
        self._file.flush()
        os.fsync(self._file.fileno())
        return StagedFile(self._path, self._hash.digest(), self._size)

    def close(self) -> None:
        self._file.close()


def _make_directory(path: Path) -> None:
    """Create a directory and those above it that do not exist, each durably."""
    if not path.is_dir():
        _make_directory(path.parent)
        path.mkdir()
        _sync_directory(path.parent)


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
