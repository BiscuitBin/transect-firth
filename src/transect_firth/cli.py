# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Command-line interface for transect-firth."""

import argparse
from typing import TYPE_CHECKING

from transect_firth import __version__

if TYPE_CHECKING:
    from collections.abc import Sequence


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the transect-firth command.

    Returns:
        Configured argument parser supporting `--version`.
    """
    parser = argparse.ArgumentParser(
        prog="transect-firth",
        description="MVP HTTP receiver for Transect DuckDB database files.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the transect-firth command-line interface.

    Returns:
        Process exit status code.
    """
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help()
    return 0
import os
