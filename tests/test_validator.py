# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The layout check in its child process: its answers, its limits and its end."""

import os
import signal
import sys
from typing import TYPE_CHECKING

import anyio
import pytest

from database_files import FILE_ID, write_database_file
from transect_firth.file_id import FileId
from transect_firth.validator import (
    CheckFailedError,
    CheckLimits,
    ChildProcessValidator,
    InvalidFileError,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    """Make the directory that checks spill into.

    Returns:
        An empty directory.
    """
    path = tmp_path / "scratch"
    path.mkdir()
    return path


def _pipe(directory: Path) -> Path:
    """Make a file that a check never gets past opening.

    Returns:
        A named pipe that nothing writes to.
    """
    path = directory / "pipe"
    os.mkfifo(path)
    return path


def _is_empty(directory: Path) -> bool:
    return not any(directory.iterdir())


@pytest.mark.anyio
async def test_valid_files_pass_and_leave_nothing(tmp_path: Path, scratch: Path) -> None:
    """More files than may be checked at once all pass."""
    file_ids = [FileId(FILE_ID.run_id, number) for number in (1, 2, 3)]
    validator = ChildProcessValidator(scratch)
    async with anyio.create_task_group() as tasks:
        for file_id in file_ids:
            path = write_database_file(tmp_path / f"{file_id.file_number}.tmp", file_id)
            tasks.start_soon(validator.validate, path, file_id)
    assert _is_empty(scratch)


@pytest.mark.anyio
async def test_a_broken_file_gives_its_reason(tmp_path: Path, scratch: Path) -> None:
    """The child's reason is the error's message."""
    path = write_database_file(
        tmp_path / "file", then="UPDATE transect.producers SET service = NULL"
    )
    with pytest.raises(InvalidFileError) as caught:
        await ChildProcessValidator(scratch).validate(path, FILE_ID)
    assert str(caught.value) == "a producer has no service"
    assert _is_empty(scratch)


@pytest.mark.anyio
async def test_a_long_reason_is_cut(tmp_path: Path, scratch: Path) -> None:
    """The receiver keeps only the start of what a check says."""
    path = write_database_file(
        tmp_path / "file",
        then="UPDATE transect.tables SET name = repeat('x', 100000) WHERE name = 'job_state'",
    )
    with pytest.raises(InvalidFileError) as caught:
        await ChildProcessValidator(scratch).validate(path, FILE_ID)
    assert len(str(caught.value)) == 16 * 1024


@pytest.mark.anyio
async def test_a_check_that_crashes_does_not_blame_the_file(tmp_path: Path, scratch: Path) -> None:
    """A check that runs out of memory is a failed check, not a broken file."""
    path = write_database_file(tmp_path / "file")
    validator = ChildProcessValidator(scratch, CheckLimits(memory="100kB"))
    with pytest.raises(CheckFailedError, match=r"(?s)ended with status 1: .*OutOfMemoryException"):
        await validator.validate(path, FILE_ID)


@pytest.mark.anyio
async def test_a_check_that_takes_too_long_is_ended(tmp_path: Path, scratch: Path) -> None:
    """A check past its time is a failed one, and the next can run."""
    path = write_database_file(tmp_path / "file")
    limits = CheckLimits(seconds=0.01, concurrent=1)
    validator = ChildProcessValidator(scratch, limits)
    for _ in range(2):
        with pytest.raises(CheckFailedError, match=r"took more than 0\.01 seconds"):
            await validator.validate(path, FILE_ID)
    assert _is_empty(scratch)


@pytest.mark.anyio
async def test_a_check_past_its_address_space_fails(tmp_path: Path, scratch: Path) -> None:
    """The limit on the whole process holds, whatever DuckDB does.

    Only Linux enforces it, so only there is it set: elsewhere the check passes.
    """
    path = write_database_file(tmp_path / "file")
    validator = ChildProcessValidator(scratch, CheckLimits(address_space=64 * 1024**2))
    if sys.platform == "linux":
        with pytest.raises(CheckFailedError, match="ended with status"):
            await validator.validate(path, FILE_ID)
    else:
        await validator.validate(path, FILE_ID)


@pytest.mark.anyio
async def test_a_cancelled_check_ends_its_process(tmp_path: Path, scratch: Path) -> None:
    """A cancelled push kills a check that would not end by itself, and frees its slot."""
    validator = ChildProcessValidator(scratch, CheckLimits(concurrent=1))
    started = anyio.current_time()
    with anyio.move_on_after(1) as scope:
        await validator.validate(_pipe(tmp_path), FILE_ID)
    assert scope.cancelled_caught
    # Without the kill, the check would last until its own limit.
    assert anyio.current_time() - started < CheckLimits().seconds
    assert _is_empty(scratch)
    await validator.validate(write_database_file(tmp_path / "file"), FILE_ID)


@pytest.mark.anyio
async def test_a_check_waits_for_a_slot(tmp_path: Path, scratch: Path) -> None:
    """No more checks run at once than the limits allow."""
    stuck, path = _pipe(tmp_path), write_database_file(tmp_path / "file")
    validator = ChildProcessValidator(scratch, CheckLimits(concurrent=1))
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(validator.validate, stuck, FILE_ID)
        await anyio.wait_all_tasks_blocked()  # The pipe's check has the one slot.
        with anyio.move_on_after(3) as waiting:
            await validator.validate(path, FILE_ID)
        tasks.cancel_scope.cancel()
    assert waiting.cancelled_caught


@pytest.mark.anyio
async def test_a_check_ends_without_its_receiver(tmp_path: Path, scratch: Path) -> None:
    """The process has a limit of its own, for when a killed receiver cannot end it."""
    command = [
        *(sys.executable, "-m", "transect_firth._validate_duckdb", str(_pipe(tmp_path))),
        *(str(FILE_ID.run_id), str(FILE_ID.file_number)),
        *("256MB", str(scratch), str(2 * 1024**3), "1"),
    ]
    with anyio.fail_after(60):
        result = await anyio.run_process(command, check=False)
    assert result.returncode == -signal.SIGALRM
