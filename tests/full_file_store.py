# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""A `FileStore` whose disk fills up between staging a file and giving it its name."""

import errno
from typing import TYPE_CHECKING

import anyio.lowlevel

if TYPE_CHECKING:
    from collections.abc import AsyncIterable
    from contextlib import AbstractAsyncContextManager

    from transect_firth.file_id import FileId
    from transect_firth.file_store import FileStore, StagedFile


class FullFileStore:
    """Stages and clears through a real store, and publishes nothing."""

    def __init__(self, real: FileStore) -> None:
        """Stage in `real`."""
        self._real = real

    def stage(self, pieces: AsyncIterable[bytes]) -> AbstractAsyncContextManager[StagedFile]:
        """Stage a body in the real store.

        Returns:
            What the real store gives.
        """
        return self._real.stage(pieces)

    @staticmethod
    async def publish(file_id: FileId, staged: StagedFile) -> None:
        """Fail to publish a file.

        Raises:
            OSError: Always.
        """
        await anyio.lowlevel.checkpoint()
        raise OSError(errno.ENOSPC, f"no room for {file_id} {staged}")

    async def clear_staging(self) -> None:
        """Clear the real store's staging files."""
        await self._real.clear_staging()
