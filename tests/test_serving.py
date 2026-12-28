# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The receiver on a real port: bodies that break off, starting, stopping and the command."""

import os
import re
import signal
import socket
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import anyio.abc
import httpx2
import pytest

from database_files import FILE_ID, write_database_file
from pushing import CONTENT_TYPE, confirmation, path_of, push
from transect_firth.serving import START_ERRORS, ServeSettings, serve, server_config

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

PATIENCE = 60
"""Seconds that anything here may take on a busy machine before the test fails."""


def _body(directory: Path) -> bytes:
    return write_database_file(directory / "made.duckdb").read_bytes()


def _stored(root: Path) -> list[bytes]:
    return [path.read_bytes() for path in (root / "runs").glob("*/*")]


@asynccontextmanager
async def _serving(root: Path, max_file_size: int = 1024**3) -> AsyncGenerator[str]:
    """Serve `root` on a free port, and stop when the context ends.

    Yields:
        The URL to push to.
    """
    stop = anyio.Event()
    settings = ServeSettings(root, "127.0.0.1", 0, max_file_size)
    with anyio.fail_after(PATIENCE):
        async with anyio.create_task_group() as tasks:
            (url,) = await tasks.start(partial(serve, settings, stop.wait))
            try:
                yield url
            finally:
                stop.set()


async def _exchange(url: str, content_length: int, sent: bytes) -> bytes:
    """Send a push by hand and end the sending half of the connection after `sent`.

    Returns:
        Everything the receiver answers.
    """
    port = httpx2.URL(url).port
    assert port is not None
    head = (
        f"PUT {path_of()} HTTP/1.1\r\nHost: receiver\r\nContent-Type: {CONTENT_TYPE}\r\n"
        f"Content-Length: {content_length}\r\n\r\n"
    )
    answer = b""
    async with await anyio.connect_tcp("127.0.0.1", port) as connection:
        await connection.send(head.encode() + sent)
        await connection.send_eof()
        async for piece in connection:
            answer += piece
    return answer


@pytest.mark.anyio
async def test_a_body_that_breaks_off_is_an_ordinary_failure(tmp_path: Path) -> None:
    """On a first push and on a repeat, a short body stores nothing and is not refused."""
    root, body = tmp_path / "data", _body(tmp_path)
    async with _serving(root) as url, httpx2.AsyncClient(base_url=url) as client:
        for expected in (201, 200):
            answer = await _exchange(url, len(body), body[:-1])
            assert answer.startswith(b"HTTP/1.1 400 "), answer
            assert b'"error"' in answer
            assert b"refused" not in answer

            whole = await push(client, body)
            assert (whole.status_code, whole.json()) == (expected, confirmation())
    assert _stored(root) == [body]


@pytest.mark.anyio
async def test_a_client_that_goes_away_lets_its_file_go(tmp_path: Path) -> None:
    """A connection that is dropped in mid-body does not hold the file up."""
    root, body = tmp_path / "data", _body(tmp_path)
    async with _serving(root) as url, httpx2.AsyncClient(base_url=url) as client:
        port = httpx2.URL(url).port
        assert port is not None
        async with await anyio.connect_tcp("127.0.0.1", port) as connection:
            await connection.send(
                f"PUT {path_of()} HTTP/1.1\r\nHost: receiver\r\n"
                f"Content-Type: {CONTENT_TYPE}\r\nContent-Length: 1000\r\n\r\nhalf".encode()
            )
        while (answer := await push(client, body)).status_code != httpx2.codes.CREATED:
            assert answer.status_code == httpx2.codes.SERVICE_UNAVAILABLE
            await anyio.sleep(0.01)
    assert _stored(root) == [body]


@pytest.mark.anyio
async def test_early_answers_reach_a_client_that_sends_first(tmp_path: Path) -> None:
    """A body of several MiB is read off the socket, so its answer is not lost to a reset."""
    body = b"x" * (8 * 1024**2)
    async with (
        _serving(tmp_path / "data", max_file_size=1) as url,
        httpx2.AsyncClient(base_url=url, timeout=PATIENCE) as client,
    ):
        for path, content_type, status in (
            (path_of(), CONTENT_TYPE, 413),
            (path_of(), "text/plain", 415),
            ("/v1/runs/none/files/1", CONTENT_TYPE, 404),
        ):
            answer = await push(client, body, path, content_type=content_type)
            assert answer.status_code == status


@pytest.mark.anyio
async def test_a_longer_body_than_is_read_harms_nothing(tmp_path: Path) -> None:
    """Past 64 MiB the answer may be lost to a reset, but the receiver carries on."""
    root, body = tmp_path / "data", _body(tmp_path)
    too_long = b"x" * (80 * 1024**2)
    async with (
        _serving(root, max_file_size=len(body)) as url,
        httpx2.AsyncClient(base_url=url, timeout=PATIENCE) as client,
    ):
        try:
            answer = await push(client, too_long)
        except httpx2.TransportError:
            pass
        else:
            assert answer.status_code == httpx2.codes.CONTENT_TOO_LARGE
            assert answer.headers["connection"] == "close"
        assert _stored(root) == []
        assert (await push(client, body)).status_code == httpx2.codes.CREATED
    assert _stored(root) == [body]


@pytest.mark.anyio
async def test_a_push_under_way_is_answered_before_a_stop(tmp_path: Path) -> None:
    """Stopping takes no new connection and still lets a push finish."""
    root, body = tmp_path / "data", _body(tmp_path)
    settings = ServeSettings(root, "127.0.0.1", 0, 1024**3)
    stop = anyio.Event()

    async def push_across_the_stop(client: httpx2.AsyncClient) -> httpx2.Response:
        async def pieces() -> AsyncGenerator[bytes]:
            yield body[:1000]
            # On a second connection: its answer shows that the push's was taken first.
            assert (await client.get("/healthz")).status_code == httpx2.codes.OK
            stop.set()
            await anyio.sleep(0.1)
            yield body[1000:]

        return await push(client, pieces(), content_length=str(len(body)))

    with anyio.fail_after(PATIENCE):
        async with anyio.create_task_group() as tasks:
            (url,) = await tasks.start(partial(serve, settings, stop.wait))
            async with httpx2.AsyncClient(base_url=url, timeout=PATIENCE) as client:
                answer = await push_across_the_stop(client)
                with pytest.raises(httpx2.TransportError):
                    await client.get("/healthz")

    assert (answer.status_code, answer.json()) == (201, confirmation())
    assert _stored(root) == [body]


@pytest.mark.anyio
async def test_a_port_in_use_stops_the_start(tmp_path: Path) -> None:
    """What `serve` raises then is one of `START_ERRORS`."""
    async with _serving(tmp_path / "one") as url:
        port = httpx2.URL(url).port
        assert port is not None
        settings = ServeSettings(tmp_path / "two", "127.0.0.1", port, 1)
        with pytest.RaisesGroup(
            pytest.RaisesExc(START_ERRORS), allow_unwrapped=True, flatten_subgroups=True
        ):
            await serve(settings, anyio.sleep_forever)


@pytest.mark.parametrize(
    ("host", "bind"), [("127.0.0.1", "127.0.0.1:8080"), ("::1", "[::1]:8080")]
)
def test_the_server_listens_where_it_is_told(tmp_path: Path, host: str, bind: str) -> None:
    """An IPv6 address is bracketed, and a pausing push outlives the read timeout."""
    config = server_config(ServeSettings(tmp_path, host, 8080, 1))
    assert config.bind == [bind]
    assert config.read_timeout is not None
    assert config.read_timeout > 30  # ruff: ignore[magic-value-comparison]  the client's attempt


# ------------------------------------------------------------- the command ---


@asynccontextmanager
async def _serve_process(root: Path) -> AsyncGenerator[tuple[anyio.abc.Process, str]]:
    """Run `transect-firth serve` on a free port as a process of its own.

    Yields:
        The process and the URL it says it listens on.
    """
    command = [*(sys.executable, "-m", "transect_firth", "serve"), "--data-dir", str(root)]
    with anyio.fail_after(PATIENCE):
        async with await anyio.open_process([*command, "--port", "0"]) as process:
            assert process.stderr is not None
            said = ""
            while (found := re.search(r"http://127\.0\.0\.1:\d+", said)) is None:
                said += (await process.stderr.receive()).decode()
            yield process, found[0]


@pytest.mark.anyio
@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT])
async def test_the_command_serves_until_it_is_signalled(
    tmp_path: Path, stop: signal.Signals
) -> None:
    """A real process stores a push, exits 0 on a signal, and knows the file when run again."""
    root, body = tmp_path / "data", _body(tmp_path)
    for expected in (201, 200):
        async with _serve_process(root) as (process, url):
            async with httpx2.AsyncClient(base_url=url, timeout=PATIENCE) as client:
                assert (await client.get("/healthz")).json() == {"status": "ok"}
                answer = await push(client, body)
                assert (answer.status_code, answer.json()) == (expected, confirmation())
            process.send_signal(stop)
            assert await process.wait() == 0
        assert _stored(root) == [body]


@pytest.mark.anyio
async def test_a_confirmed_file_survives_a_kill(tmp_path: Path) -> None:
    """A receiver killed right after it confirmed a file knows it, and has it, when run again."""
    root, body = tmp_path / "data", _body(tmp_path)
    for expected in (201, 200):
        async with _serve_process(root) as (process, url):
            async with httpx2.AsyncClient(base_url=url, timeout=PATIENCE) as client:
                assert (await push(client, body)).status_code == expected
            os.kill(process.pid, signal.SIGKILL)
            await process.wait()
    assert _stored(root) == [body]
    assert (root / "runs" / str(FILE_ID.run_id) / "1.duckdb").exists()


def _peak_memory(process: anyio.abc.Process) -> int | None:
    """Give the most memory the process has held, where `/proc` tells it.

    Returns:
        The peak in bytes on Linux, and None elsewhere.
    """
    peak: int | None = None
    if sys.platform == "linux":
        status = Path(f"/proc/{process.pid}/status").read_text(encoding="utf-8")
        found = re.search(r"VmHWM:\s+(\d+) kB", status)
        assert found is not None
        peak = int(found[1]) * 1024
    return peak


@pytest.mark.anyio
async def test_bodies_sent_at_once_do_not_pile_up_in_memory(tmp_path: Path) -> None:
    """A client that sends faster than the disk takes is slowed down, not buffered.

    The peak is compared on Linux only. Elsewhere the bodies are still sent and answered.
    """
    pushes, size, piece = 16, 32 * 1024**2, bytes(1024**2)
    answers: list[bytes] = []
    async with _serve_process(tmp_path / "data") as (process, url):

        async def send(file_number: int) -> None:
            path = path_of(replace(FILE_ID, file_number=file_number))
            port = httpx2.URL(url).port
            assert port is not None
            async with await anyio.connect_tcp("127.0.0.1", port) as connection:
                # The body follows the head at once, as Transect's client sends it.
                await connection.send(
                    f"PUT {path} HTTP/1.1\r\nHost: receiver\r\nConnection: close\r\n"
                    f"Content-Type: {CONTENT_TYPE}\r\nContent-Length: {size}\r\n\r\n".encode()
                    + piece
                )
                for _ in range(size // len(piece) - 1):
                    await connection.send(piece)
                answers.append(b"".join([part async for part in connection]))

        before = _peak_memory(process)
        async with anyio.create_task_group() as tasks:
            for file_number in range(1, pushes + 1):
                tasks.start_soon(send, file_number)
        after = _peak_memory(process)
        process.terminate()
        assert await process.wait() == 0
    if before is not None and after is not None:
        assert after - before < 2 * size
    # Each body was read to its end, and only then found to be no database.
    assert [answer[:13] for answer in answers] == [b"HTTP/1.1 500 "] * pushes


@pytest.mark.anyio
async def test_a_start_that_fails_says_why_and_exits_1(tmp_path: Path) -> None:
    """A port in use and a data directory that is a file are one line each, not a traceback."""
    (tmp_path / "file").touch()
    with socket.create_server(("127.0.0.1", 0)) as taken:
        for data, port, reason in (
            ("data", taken.getsockname()[1], "in use"),
            ("file", 0, "file"),
        ):
            command = [*(sys.executable, "-m", "transect_firth", "serve", "--port", str(port))]
            result = await anyio.run_process(
                [*command, "--data-dir", str(tmp_path / data)], check=False
            )
            assert result.returncode == 1
            assert result.stdout == b""
            last = result.stderr.decode().splitlines()[-1]
            assert last.startswith("transect-firth serve: cannot serve: ")
            assert reason in last
            assert "Traceback" not in result.stderr.decode()
