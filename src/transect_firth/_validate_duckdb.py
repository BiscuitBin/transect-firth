# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The layout check's child process: `python -m transect_firth._validate_duckdb`.

It takes its limits before it loads DuckDB, checks one file, and says what it found by its
exit status: 0 for a valid file, and `BROKEN_FILE_STATUS`, with the reason on stdout, for a
broken one. Any other status means that the check itself failed.
"""

import resource
import signal
import sys
from pathlib import Path
from uuid import UUID

BROKEN_FILE_STATUS = 3


def main(argv: list[str]) -> int:
    """Check the file the arguments name.

    The arguments are the path, the run id, the file number, DuckDB's memory limit, the
    directory to spill into, the address space limit in bytes and the seconds after which
    the process ends itself, in case the receiver was killed and cannot end it.

    Returns:
        The process exit status.
    """
    path, run_id, file_number, memory_limit, spill_directory, address_space, seconds = argv
    signal.alarm(int(seconds))
    if sys.platform == "linux":  # macOS does not enforce RLIMIT_AS, and refuses to lower it
        resource.setrlimit(resource.RLIMIT_AS, (int(address_space), int(address_space)))

    from transect_firth.file_id import FileId  # ruff: ignore[import-outside-top-level]  after the limit is set
    from transect_firth.layout import (  # ruff: ignore[import-outside-top-level]  loads DuckDB, which must come after the limit is set
        BrokenFileError,
        CheckSettings,
        check_database_file,
    )

    try:
        check_database_file(
            Path(path),
            FileId(UUID(run_id), int(file_number)),
            CheckSettings(memory_limit, Path(spill_directory)),
        )
    except BrokenFileError as error:
        sys.stdout.write(str(error))
        return BROKEN_FILE_STATUS
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
