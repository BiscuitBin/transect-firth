# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""CLI tests exercising `transect-firth` and `python -m transect_firth` via anyio."""

import importlib.metadata
import shutil
import sys
from pathlib import Path

import anyio
import pytest

from transect_firth.cli import main, serve_command
from transect_firth.serving import ServeSettings

USAGE_ERROR = 2


def _version_line() -> str:
    """Return the expected `--version` output line from installed metadata."""
    return f"transect-firth {importlib.metadata.version('transect-firth')}\n"


def _console_script() -> str:
    """Locate the installed `transect-firth` console script beside the active Python.

    Returns:
        Absolute path to the installed `transect-firth` executable.
    """
    script = shutil.which("transect-firth", path=str(Path(sys.executable).parent))
    assert script is not None, f"no transect-firth console script beside {sys.executable}"
    return script


@pytest.mark.anyio
async def test_installed_console_script_prints_version_and_help() -> None:
    """The installed `transect-firth` console script handles `--version` and `--help`."""
    script = _console_script()

    version_result = await anyio.run_process([script, "--version"], check=False)
    assert version_result.returncode == 0, version_result.stderr.decode("utf-8", errors="replace")
    assert version_result.stdout.decode("utf-8") == _version_line()
    assert version_result.stderr == b""

    help_result = await anyio.run_process([script, "--help"], check=False)
    assert help_result.returncode == 0, help_result.stderr.decode("utf-8", errors="replace")
    assert "--version" in help_result.stdout.decode("utf-8")
    assert help_result.stderr == b""


@pytest.mark.anyio
async def test_python_m_transect_firth_prints_version() -> None:
    """`python -I -m transect_firth --version` prints the installed version line."""
    result = await anyio.run_process(
        [sys.executable, "-I", "-m", "transect_firth", "--version"],
        check=False,
    )

    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert result.stdout.decode("utf-8") == _version_line()
    assert result.stderr == b""


@pytest.mark.anyio
async def test_unknown_option_exits_with_usage_error() -> None:
    """An unrecognized flag exits 2 and reports the error on stderr."""
    result = await anyio.run_process([_console_script(), "--no-such-option"], check=False)

    assert result.returncode == USAGE_ERROR
    assert result.stdout == b""
    assert "unrecognized arguments" in result.stderr.decode("utf-8")


def test_main_with_no_arguments_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    """Calling `main([])` prints usage help and returns 0."""
    exit_code = main([])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "usage: transect-firth" in captured.out
    assert "--version" in captured.out
    assert not captured.err


def test_serve_command_reads_its_options(tmp_path: Path) -> None:
    """The `serve` command gives its options, and its defaults, to what runs it."""
    seen: list[ServeSettings] = []
    command = serve_command(seen.append)

    command(["--data-dir", str(tmp_path)], standalone_mode=False)
    command(
        [
            *("--data-dir", str(tmp_path), "--host", "::1", "--port", "0"),
            *("--max-file-size", "10"),
        ],
        standalone_mode=False,
    )

    assert seen == [
        ServeSettings(tmp_path, "127.0.0.1", 8080, 256 * 1024**2),
        ServeSettings(tmp_path, "::1", 0, 10),
    ]


@pytest.mark.parametrize("args", [[], ["--data-dir", "x", "--port", "65536"]])
def test_serve_command_reports_a_usage_error(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing data directory and an impossible port exit 2 and run nothing."""
    seen: list[ServeSettings] = []
    with pytest.raises(SystemExit) as caught:
        serve_command(seen.append)(args)
    assert caught.value.code == USAGE_ERROR
    assert capsys.readouterr().err
    assert seen == []
