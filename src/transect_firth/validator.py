# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The layout check as the receiver sees it: a child process for each file."""

import contextlib
import math
import os
import signal
import sys
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Protocol

import anyio
import anyio.abc

from transect_firth._validate_duckdb import BROKEN_FILE_STATUS

if TYPE_CHECKING:
    from pathlib import Path

    from transect_firth.file_id import FileId

_OUTPUT_LIMIT = 16 * 1024


class FileCheckError(Exception):
    """A file did not pass the check. It must not be stored; the client keeps it."""


class InvalidFileError(FileCheckError):
    """The file is unreadable or breaks the layout. The message says how."""


class CheckFailedError(FileCheckError):
    """The check did not finish: it crashed, ran out of memory or took too long.

    It says nothing certain about the file, though a damaged file can cause it.
    """


class DuckDBValidator(Protocol):
    """Checks a staged file before it is stored."""

    async def validate(self, path: Path, file_id: FileId) -> None:
        """Return only if the file at `path` is a valid push of `file_id`.

        Raises:
            FileCheckError: If the file must not be stored.
        """
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class CheckLimits:
    """What one check may use, and how many run at a time.

    `memory` is DuckDB's own limit, past which it spills to disk. `address_space` is the
    process's, in bytes, enforced on Linux only. It bounds virtual memory, of which DuckDB
    reserves far more than it uses, so it is only a backstop against a runaway check.
    """

    seconds: float = 25
    concurrent: int = 2
    memory: str = "256MB"
    address_space: int = 2 * 1024**3


class ChildProcessValidator:
    """A `DuckDBValidator` that runs each check in a new process.

    A file that crashes DuckDB or makes it allocate without limit takes only that process
    with it.
    """

    def __init__(self, scratch: Path, limits: CheckLimits | None = None) -> None:
        """Spill to temporary directories made under `scratch`."""
        self._scratch = scratch
        self._limits = limits or CheckLimits()
        self._slots = anyio.CapacityLimiter(self._limits.concurrent)

    async def validate(self, path: Path, file_id: FileId) -> None:
        """Check a staged file. See `DuckDBValidator.validate`.

        Raises:
            InvalidFileError: If the file is unreadable or breaks the layout.
            CheckFailedError: If the check did not finish.
        """
        async with self._slots, anyio.TemporaryDirectory(dir=str(self._scratch)) as spill:
            command = [
                *(sys.executable, "-I", "-B", "-m", "transect_firth._validate_duckdb"),
                *(str(path), str(file_id.run_id), str(file_id.file_number)),
                *(self._limits.memory, spill, str(self._limits.address_space)),
                str(math.ceil(self._limits.seconds) + 1),
            ]
            try:
                with anyio.fail_after(self._limits.seconds):
                    status, output, errors = await _run(command)
            except TimeoutError as error:
                msg = f"the layout check took more than {self._limits.seconds} seconds"
                raise CheckFailedError(msg) from error
        if status == BROKEN_FILE_STATUS:
            raise InvalidFileError(output)
        if status != 0:
            msg = f"the layout check ended with status {status}: {errors}"
            raise CheckFailedError(msg)


async def _run(command: list[str]) -> tuple[int, str, str]:
    """Run a command in a process group of its own, which never outlives this call.

    Returns:
        Its exit status, and the start of its stdout and stderr.
    """
    process = await anyio.open_process(command, start_new_session=True)
    try:
        if process.stdin is not None:
            await process.stdin.aclose()
        output, errors = bytearray(), bytearray()
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(_read_start, process.stdout, output)
            tasks.start_soon(_read_start, process.stderr, errors)
        status = await process.wait()
    finally:
        with anyio.CancelScope(shield=True):
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            await process.aclose()
    decode = partial(bytes.decode, errors="replace")
    return status, decode(bytes(output)), decode(bytes(errors))


async def _read_start(stream: anyio.abc.ByteReceiveStream | None, start: bytearray) -> None:
    """Read a stream to its end, keeping only its start."""
    if stream is not None:
        async for piece in stream:
            start += piece[: _OUTPUT_LIMIT - len(start)]
