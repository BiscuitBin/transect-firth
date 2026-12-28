# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The name of a pushed database file: the run id and the file number."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from uuid import UUID

MAX_FILE_NUMBER = 2**63 - 1
"""The largest file number: `transect.file.file_number` is a signed 64-bit integer."""


@dataclass(frozen=True, slots=True)
class FileId:
    """One database file of one run, as the push URL names it.

    The run id is a `UUID` rather than text, so every use of it (a path, a query, an
    answer) has the one lower-case hyphenated spelling, `str(file_id.run_id)`.
    """

    run_id: UUID
    file_number: int

    def __post_init__(self) -> None:
        """Reject a file number outside the range the contract allows.

        Raises:
            ValueError: If the file number is below 1 or above `MAX_FILE_NUMBER`.
        """
        if not 1 <= self.file_number <= MAX_FILE_NUMBER:
            msg = f"file number {self.file_number} is not between 1 and {MAX_FILE_NUMBER}"
            raise ValueError(msg)
