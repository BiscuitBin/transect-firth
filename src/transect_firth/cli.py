# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Command-line interface for transect-firth."""

import argparse
import logging
import signal
import sys
from pathlib import Path  # ruff: ignore[typing-only-standard-library-import]  Typer reads the annotations at run time
from typing import TYPE_CHECKING, Annotated

import anyio
import typer

from transect_firth import __version__
from transect_firth.serving import START_ERRORS, ServeSettings, serve

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

DEFAULT_MAX_FILE_SIZE = 256 * 1024**2
"""Ten times the size at which Transect's client closes a file, and small enough to be stored
well inside the time it gives a push."""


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


def serve_command(run: Callable[[ServeSettings], None]) -> typer.Typer:
    """Build the `serve` command, which reads its options and hands them to `run`.

    Returns:
        A Typer application whose one command is `serve`.
    """
    app = typer.Typer(add_completion=False)

    @app.command("serve")
    def _serve(
        data_dir: Annotated[Path, typer.Option(help="Directory to keep pushed files in.")],
        host: Annotated[str, typer.Option(help="Address to listen on.")] = "127.0.0.1",
        port: Annotated[int, typer.Option(min=0, max=65535, help="Port to listen on.")] = 8080,
        max_file_size: Annotated[
            int, typer.Option(min=1, help="Largest file to accept, in bytes.")
        ] = DEFAULT_MAX_FILE_SIZE,
    ) -> None:
        """Accept database files that Transect's client pushes."""
        run(ServeSettings(data_dir, host, port, max_file_size))

    return app


def run_receiver(settings: ServeSettings) -> None:
    """Serve until SIGTERM or SIGINT.

    Raises:
        typer.Exit: With status 1, after saying why, if the receiver cannot start.
    """
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    problems: list[BaseException] = []
    try:
        # Not asyncio: there, anyio 4.16.0 reads an accepted connection into memory without
        # limit when bytes arrive faster than they are taken, so pushes would pile up in it.
        anyio.run(_serve_until_signalled, settings, backend="trio")
    except* START_ERRORS as group:
        problems.append(group)
    if problems:
        problem = problems[0]
        while isinstance(problem, BaseExceptionGroup):
            problem = problem.exceptions[0]
        typer.echo(f"transect-firth serve: cannot serve: {problem}", err=True)
        raise typer.Exit(1)


async def _serve_until_signalled(settings: ServeSettings) -> None:
    # Open before the data directory is, so that no signal finds the default action.
    with anyio.open_signal_receiver(signal.SIGTERM, signal.SIGINT) as signals:

        async def signalled() -> None:
            async for _ in signals:
                return

        await serve(settings, signalled)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the transect-firth command-line interface.

    Returns:
        Process exit status code.
    """
    arguments = sys.argv[1:] if argv is None else list(argv)
    if arguments[:1] == ["serve"]:
        sys.exit(serve_command(run_receiver)(arguments[1:], prog_name="transect-firth serve"))
    parser = build_parser()
    parser.parse_args(arguments)
    parser.print_help()
    return 0
