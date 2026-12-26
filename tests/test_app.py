# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The HTTP application in process: every answer of Transect's push contract, and health."""

import hashlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import anyio
import anyio.lowlevel
import httpx2
import pytest

from database_files import FILE_ID, OTHER_RUN, definition_text, write_database_file
from full_file_store import FullFileStore
from pushing import CONTENT_TYPE, confirmation, path_of, push, refusal
from transect_firth.app import PushLimits, create_app
from transect_firth.file_id import MAX_FILE_NUMBER, FileId
from transect_firth.ledger import LedgerError, StoredFile
from transect_firth.storage import Storage, open_storage
from transect_firth.validator import CheckLimits, ChildProcessValidator

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from pathlib import Path

    from transect_firth.validator import DuckDBValidator

LIMITS = PushLimits(max_file_size=1024**3)
SECOND = replace(FILE_ID, file_number=2)
# SQL that leaves a file valid and changes its bytes.
HARMLESS = "CREATE TABLE ops.not_listed (anything INTEGER)"


@dataclass(frozen=True)
class _Receiver:
    client: httpx2.AsyncClient
    storage: Storage


@asynccontextmanager
async def _client(
    storage: Storage, limits: PushLimits = LIMITS, validator: DuckDBValidator | None = None
) -> AsyncGenerator[httpx2.AsyncClient]:
    app = create_app(storage, validator or ChildProcessValidator(storage.scratch), limits)
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://receiver") as client:
        yield client


@asynccontextmanager
async def _receiver(
    root: Path, limits: PushLimits = LIMITS, validator: DuckDBValidator | None = None
) -> AsyncGenerator[_Receiver]:
    async with open_storage(root) as storage, _client(storage, limits, validator) as client:
        yield _Receiver(client, storage)


def _file(
    directory: Path,
    file_id: FileId = FILE_ID,
    *,
    rows: bool = True,
    then: str = "",
    definition: str | None = None,
) -> bytes:
    path = directory / "made.duckdb"
    path.unlink(missing_ok=True)
    write_database_file(path, file_id, rows=rows, then=then, request_log_definition=definition)
    return path.read_bytes()


def _stored(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for folder in ("runs", "staging")
        for path in (root / folder).rglob("*")
        if path.is_file()
    }


def _name(file_id: FileId = FILE_ID) -> str:
    return f"runs/{file_id.run_id}/{file_id.file_number}.duckdb"


def _change_times(root: Path) -> dict[Path, int]:
    """Say when each directory and file of the store last changed.

    Returns:
        The times by path. A file that came and went shows in its directory's.
    """
    return {
        path: path.stat().st_mtime_ns
        for folder in ("runs", "staging")
        for path in (root / folder, *(root / folder).rglob("*"))
    }


def _assert_failure(answer: httpx2.Response, status: int) -> None:
    """Assert an ordinary failure, which the client reads as neither of the other two."""
    assert answer.status_code == status, answer.text
    assert set(answer.json()) == {"error"}


async def _in_pieces(*pieces: bytes) -> AsyncGenerator[bytes]:
    for piece in pieces:
        await anyio.lowlevel.checkpoint()
        yield piece


class _HeldValidator:
    """A `DuckDBValidator` that passes every file, but only once it is let go."""

    def __init__(self) -> None:
        self.reached = anyio.Event()
        self.let_go = anyio.Event()

    async def validate(self, path: Path, file_id: FileId) -> None:
        """Wait to be let go."""
        del path, file_id
        self.reached.set()
        await self.let_go.wait()


class _BrokenLedger:
    """A `Ledger` with no records that cannot be written, or not even read."""

    def __init__(self, *, readable: bool) -> None:
        self._readable = readable

    async def find(self, file_id: FileId) -> None:
        """Know no file, or fail.

        Raises:
            LedgerError: If the ledger is not readable.
        """
        del file_id
        await anyio.lowlevel.checkpoint()
        if not self._readable:
            msg = "disk I/O error"
            raise LedgerError(msg)

    @staticmethod
    async def record(file_id: FileId, stored: StoredFile) -> None:
        """Fail to record a file.

        Raises:
            LedgerError: Always.
        """
        await anyio.lowlevel.checkpoint()
        msg = f"no room for {file_id} {stored}"
        raise LedgerError(msg)


# ---------------------------------------------------------------- storing ---


@pytest.mark.anyio
async def test_a_first_push_is_stored_and_confirmed_with_201(tmp_path: Path) -> None:
    """A file with rows of two producers is kept byte for byte, with its hash."""
    root, body = tmp_path / "data", _file(tmp_path)
    async with _receiver(root) as receiver:
        answer = await push(receiver.client, body)

        assert (answer.status_code, answer.json()) == (201, confirmation())
        assert answer.headers["content-type"] == "application/json"
        assert "location" not in answer.headers
        assert _stored(root) == {_name(): body}
        record = await receiver.storage.ledger.find(FILE_ID)
    assert record is not None
    assert (record.sha256, record.size) == (hashlib.sha256(body).digest(), len(body))
    assert record.received_at.tzinfo is not None


@pytest.mark.anyio
async def test_a_file_with_no_data_rows_is_stored(tmp_path: Path) -> None:
    """The layout's tables alone make a file to keep."""
    async with _receiver(tmp_path / "data") as receiver:
        answer = await push(receiver.client, _file(tmp_path, rows=False))
    assert (answer.status_code, answer.json()) == (201, confirmation())


@pytest.mark.anyio
async def test_leading_zeros_name_the_same_file(tmp_path: Path) -> None:
    """`/files/01` is file 1, in the answer and in the store."""
    body = _file(tmp_path)
    async with _receiver(tmp_path / "data") as receiver:
        first = await push(receiver.client, body, f"/v1/runs/{FILE_ID.run_id}/files/01")
        repeat = await push(receiver.client, body)
    assert (first.status_code, first.json()) == (201, confirmation())
    assert repeat.status_code == httpx2.codes.OK
    assert _stored(tmp_path / "data") == {_name(): body}


@pytest.mark.anyio
async def test_a_restart_forgets_nothing(tmp_path: Path) -> None:
    """After a stop and a start, a repeat is still one, and a new file is stored."""
    root, body, second = tmp_path / "data", _file(tmp_path), _file(tmp_path, SECOND)
    async with _receiver(root) as receiver:
        assert (await push(receiver.client, body)).status_code == httpx2.codes.CREATED

    async with _receiver(root) as receiver:
        repeat = await push(receiver.client, body)
        new = await push(receiver.client, second, path_of(SECOND))

    assert (repeat.status_code, repeat.json()) == (200, confirmation())
    assert (new.status_code, new.json()) == (201, confirmation(SECOND))
    assert _stored(root) == {_name(): body, _name(SECOND): second}


# ---------------------------------------------------------------- repeats ---


@pytest.mark.anyio
async def test_an_identical_repeat_is_confirmed_with_200_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """A repeat is answered from the record: no file is staged, let alone stored."""
    root, body = tmp_path / "data", _file(tmp_path)
    async with _receiver(root) as receiver:
        await push(receiver.client, body)
        record = await receiver.storage.ledger.find(FILE_ID)
        times = _change_times(root)

        answer = await push(receiver.client, body)

        assert (answer.status_code, answer.json()) == (200, confirmation())
        assert answer.headers["content-type"] == "application/json"
        assert _change_times(root) == times
        assert await receiver.storage.ledger.find(FILE_ID) == record


@pytest.mark.anyio
async def test_a_differing_repeat_is_refused_whatever_it_holds(tmp_path: Path) -> None:
    """A repeat with other bytes gets the one refusal, and the stored file stays."""
    root, body = tmp_path / "data", _file(tmp_path)
    async with _receiver(root) as receiver:
        await push(receiver.client, body)
        times = _change_times(root)
        for other in (_file(tmp_path, then=HARMLESS), b"not a database", b""):
            answer = await push(receiver.client, other)
            assert (answer.status_code, answer.json()) == (422, refusal())
            assert answer.headers["content-type"] == "application/json"
        assert _change_times(root) == times
    assert _stored(root) == {_name(): body}


@pytest.mark.anyio
async def test_a_repeat_whose_hash_is_forgotten_is_confirmed(tmp_path: Path) -> None:
    """That the file was stored is known without its hash, so nothing is compared."""
    async with _receiver(tmp_path / "data") as receiver:
        forgotten = StoredFile(None, 1, datetime(2026, 12, 26, tzinfo=UTC))
        await receiver.storage.ledger.record(FILE_ID, forgotten)
        for body in (_file(tmp_path), b"anything"):
            answer = await push(receiver.client, body)
            assert (answer.status_code, answer.json()) == (200, confirmation())
    assert _stored(tmp_path / "data") == {}


# -------------------------------------------------------- ordinary failures ---


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    [
        f"/v1/runs/{str(FILE_ID.run_id).upper()}/files/1",
        f"/v1/runs/{FILE_ID.run_id.hex}/files/1",
        f"/v1/runs/{{{FILE_ID.run_id}}}/files/1",
        f"/v1/runs/{FILE_ID.run_id}%0A/files/1",
        "/v1/runs/../files/1",
        *(
            f"/v1/runs/{FILE_ID.run_id}/files/{number}"
            for number in ("0", "-1", "+1", "1.0", "one", "1_0", "%C2%B2", "%D9%A1", "1%0A")
        ),
        f"/v1/runs/{FILE_ID.run_id}/files/{MAX_FILE_NUMBER + 1}",
        f"/v1/runs/{FILE_ID.run_id}/files/{'9' * 5000}",
        f"/v1/runs/{FILE_ID.run_id}/files/1/",
        f"/v1/runs/{FILE_ID.run_id}/files",
    ],
)
async def test_a_path_that_names_no_file_is_not_found(tmp_path: Path, path: str) -> None:
    """A path is read strictly, and a wrong one is no refusal."""
    async with _receiver(tmp_path / "data") as receiver:
        answer = await push(receiver.client, b"body", path)
    _assert_failure(answer, 404)
    assert _stored(tmp_path / "data") == {}


@pytest.mark.anyio
async def test_the_largest_file_number_is_a_file(tmp_path: Path) -> None:
    """The range of file numbers is that of a signed 64-bit integer."""
    largest = replace(FILE_ID, file_number=MAX_FILE_NUMBER)
    async with _receiver(tmp_path / "data") as receiver:
        answer = await push(receiver.client, _file(tmp_path, largest), path_of(largest))
    assert (answer.status_code, answer.json()) == (201, confirmation(largest))


@pytest.mark.anyio
async def test_an_unknown_format_is_415_on_a_first_push_and_on_a_repeat(tmp_path: Path) -> None:
    """The format is read before anything else is known of the file."""
    body = _file(tmp_path)
    unknown = (
        "application/vnd.transect.duckdb; version=2",
        "application/vnd.transect.duckdb; version=10",
        "application/vnd.transect.duckdb",
        "application/octet-stream; version=1",
        "version=1",
        "",
        "application/vnd.transect.duckdb; version=1; version=2",
        "application/vnd.transect.duckdb; version=2; version=1",
    )
    async with _receiver(tmp_path / "data") as receiver:
        for content_type in unknown:
            _assert_failure(await push(receiver.client, body, content_type=content_type), 415)
        assert _stored(tmp_path / "data") == {}

        assert (await push(receiver.client, body)).status_code == httpx2.codes.CREATED
        for content_type in unknown:
            _assert_failure(await push(receiver.client, body, content_type=content_type), 415)
        two_lines = [("content-type", CONTENT_TYPE), ("content-type", unknown[0])]
        for headers in (two_lines, two_lines[::-1]):
            answer = await receiver.client.put(path_of(), content=body, headers=headers)
            _assert_failure(answer, 415)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "content_type",
    [
        "application/vnd.transect.duckdb;version=1",
        'Application/VND.Transect.DuckDB ; Version="1"',
        "application/vnd.transect.duckdb; later=x; version=1",
    ],
)
async def test_other_spellings_of_the_format_are_known(tmp_path: Path, content_type: str) -> None:
    """A media type is read as HTTP says, not compared as text."""
    async with _receiver(tmp_path / "data") as receiver:
        answer = await push(receiver.client, _file(tmp_path), content_type=content_type)
    assert answer.status_code == httpx2.codes.CREATED


@pytest.mark.anyio
async def test_a_push_without_a_length_is_411(tmp_path: Path) -> None:
    """Without `Content-Length` nothing tells a whole body from a short one."""
    body = _file(tmp_path)
    async with _receiver(tmp_path / "data") as receiver:
        _assert_failure(await push(receiver.client, _in_pieces(body)), 411)
        assert _stored(tmp_path / "data") == {}
        assert (await push(receiver.client, body)).status_code == httpx2.codes.CREATED
        _assert_failure(await push(receiver.client, _in_pieces(body)), 411)


@pytest.mark.anyio
@pytest.mark.parametrize("difference", [1, -1])
async def test_a_body_of_another_length_is_400_and_never_a_refusal(
    tmp_path: Path, difference: int
) -> None:
    """A body that ends short, or runs on, is an ordinary failure, also for a repeat."""
    root, body = tmp_path / "data", _file(tmp_path)
    wrong = str(len(body) + difference)
    async with _receiver(root) as receiver:
        _assert_failure(await push(receiver.client, body, content_length=wrong), 400)
        assert _stored(root) == {}
        assert await receiver.storage.ledger.find(FILE_ID) is None

        assert (await push(receiver.client, body)).status_code == httpx2.codes.CREATED
        for repeat in (body, b"other bytes"):
            length = str(len(repeat) + difference)
            _assert_failure(await push(receiver.client, repeat, content_length=length), 400)
    assert _stored(root) == {_name(): body}


@pytest.mark.anyio
async def test_too_large_a_file_is_413_only_when_it_is_not_a_repeat(tmp_path: Path) -> None:
    """A stored file stays confirmed after the limit is lowered past it."""
    root, body, second = tmp_path / "data", _file(tmp_path), _file(tmp_path, SECOND)
    async with open_storage(root) as storage:
        async with _client(storage, PushLimits(max_file_size=len(body))) as client:
            assert (await push(client, body)).status_code == httpx2.codes.CREATED
        async with _client(storage, PushLimits(max_file_size=len(second) - 1)) as client:
            _assert_failure(await push(client, second, path_of(SECOND)), 413)
            repeat = await push(client, body)
            assert (repeat.status_code, repeat.json()) == (200, confirmation())
            differing = await push(client, body + b"more")
            assert (differing.status_code, differing.json()) == (422, refusal())
        assert _stored(root) == {_name(): body}


BROKEN_FILES: dict[str, Callable[[Path], bytes]] = {
    "not a database": lambda _: b"not a database",
    "empty": lambda _: b"",
    "cut short": lambda directory: _file(directory)[:20_000],
    "another run inside": lambda directory: _file(directory, replace(FILE_ID, run_id=OTHER_RUN)),
    "another number inside": lambda directory: _file(directory, SECOND),
    "a definition without a kind": lambda directory: _file(
        directory, definition=definition_text(kind=None)
    ),
}
BROKEN_LAYOUTS = {
    "an unknown layout version": "UPDATE transect.file SET layout_version = 2",
    "a producer with no service": "UPDATE transect.producers SET service = NULL",
    "a producer twice": (
        "INSERT INTO transect.producers (run_id, service) VALUES (getvariable('other'), 's')"
    ),
    "a row with no producer": (
        "DELETE FROM transect.producers WHERE run_id = getvariable('other')"
    ),
    "a NULL position": "UPDATE ops.request_log SET _transect_position = NULL",
    "a position twice": "INSERT INTO ops.request_log FROM ops.request_log",
    "no declared column": "ALTER TABLE ops.request_log DROP ms",
    "a column of another type": "ALTER TABLE ops.request_log ALTER status TYPE VARCHAR",
    "no level column": "ALTER TABLE ops.request_log DROP _transect_tenant_env",
    "a level column for no level": (
        "ALTER TABLE ops.request_log ADD COLUMN _transect_tenant_team VARCHAR"
    ),
    "a level missing on an attributed row": (
        "INSERT INTO ops.request_log VALUES"
        " (getvariable('writer'), 9, now(), 'attributed', 'acme', NULL, '/', 1, 1)"
    ),
    "a keyed slot twice": (
        "INSERT INTO ops.job_state VALUES"
        " (getvariable('other'), 9, now(), 'attributed', 'acme', 7, 'late')"
    ),
}


@pytest.mark.anyio
async def test_a_broken_file_is_500_and_is_not_stored(tmp_path: Path) -> None:
    """No broken file is kept, so none stands in the way of a good one."""
    root, body = tmp_path / "data", _file(tmp_path)
    broken = {name: make(tmp_path) for name, make in BROKEN_FILES.items()} | {
        name: _file(tmp_path, then=sql) for name, sql in BROKEN_LAYOUTS.items()
    }
    async with _receiver(root) as receiver:
        for name, bad in broken.items():
            answer = await push(receiver.client, bad)
            assert answer.status_code == httpx2.codes.INTERNAL_SERVER_ERROR, name
            assert set(answer.json()) == {"error"}, name
            assert _stored(root) == {}, name
            assert await receiver.storage.ledger.find(FILE_ID) is None, name

        good = await push(receiver.client, body)
        assert (good.status_code, good.json()) == (201, confirmation())
    assert _stored(root) == {_name(): body}


@pytest.mark.anyio
async def test_a_check_that_does_not_finish_is_500(tmp_path: Path) -> None:
    """A check that takes too long stores nothing, and the next push gets a new one."""
    root, body = tmp_path / "data", _file(tmp_path)
    async with open_storage(root) as storage:
        hasty = ChildProcessValidator(storage.scratch, CheckLimits(seconds=0.001))
        async with _client(storage, validator=hasty) as client:
            _assert_failure(await push(client, body), 500)
        assert _stored(root) == {}
        async with _client(storage) as client:
            assert (await push(client, body)).status_code == httpx2.codes.CREATED


@pytest.mark.anyio
@pytest.mark.parametrize("readable", [True, False])
async def test_a_file_that_cannot_be_recorded_is_500(tmp_path: Path, *, readable: bool) -> None:
    """Nothing is confirmed without its record, and the retry is a first push again."""
    root, body = tmp_path / "data", _file(tmp_path)
    async with open_storage(root) as storage:
        broken = replace(storage, ledger=_BrokenLedger(readable=readable))
        async with _client(broken) as client:
            _assert_failure(await push(client, body), 500)
        # The record may still have reached the disk, so the file is not deleted.
        assert _stored(root) == ({_name(): body} if readable else {})
        assert await storage.ledger.find(FILE_ID) is None
        async with _client(storage) as client:
            answer = await push(client, body)
            assert (answer.status_code, answer.json()) == (201, confirmation())
        assert _stored(root) == {_name(): body}


@pytest.mark.anyio
async def test_a_file_that_cannot_be_published_is_500_and_has_no_record(tmp_path: Path) -> None:
    """The record comes after the file, so the retry is not taken for a repeat."""
    root, body = tmp_path / "data", _file(tmp_path)
    async with open_storage(root) as storage:
        broken = replace(storage, files=FullFileStore(storage.files))
        async with _client(broken) as client:
            _assert_failure(await push(client, body), 500)
        assert _stored(root) == {}
        assert await storage.ledger.find(FILE_ID) is None
        async with _client(storage) as client:
            answer = await push(client, body)
            assert (answer.status_code, answer.json()) == (201, confirmation())
        assert _stored(root) == {_name(): body}


@pytest.mark.anyio
async def test_a_file_still_being_stored_is_503_and_others_are_not(tmp_path: Path) -> None:
    """Only the file being stored is held up, and only until it is stored."""
    root, body = tmp_path / "data", _file(tmp_path)
    validator = _HeldValidator()
    answers: list[httpx2.Response] = []
    async with _receiver(root, validator=validator) as receiver:

        async def first() -> None:
            answers.append(await push(receiver.client, body))

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(first)
            await validator.reached.wait()
            for other in (body, b"other bytes"):
                _assert_failure(await push(receiver.client, other), 503)
            unknown = await push(receiver.client, body, content_type="text/plain")
            _assert_failure(unknown, 415)

            await receiver.storage.ledger.record(
                SECOND, StoredFile(None, 1, datetime(2026, 12, 26, tzinfo=UTC))
            )
            repeat = await push(receiver.client, body, path_of(SECOND))
            assert repeat.status_code == httpx2.codes.OK
            validator.let_go.set()

        assert [answer.status_code for answer in answers] == [201]
        assert (await push(receiver.client, body)).status_code == httpx2.codes.OK
    assert _stored(root) == {_name(): body}


@pytest.mark.anyio
async def test_a_cancelled_push_lets_its_file_go(tmp_path: Path) -> None:
    """A push cut off before it is stored leaves nothing, and the file can be pushed again."""
    root, body = tmp_path / "data", _file(tmp_path)
    validator = _HeldValidator()
    async with _receiver(root, validator=validator) as receiver:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(push, receiver.client, body)
            await validator.reached.wait()
            tasks.cancel_scope.cancel()
        assert _stored(root) == {}
        validator.let_go.set()
        assert (await push(receiver.client, body)).status_code == httpx2.codes.CREATED


# --------------------------------------------------------- the answer's trip ---


@pytest.mark.anyio
async def test_an_early_answer_waits_for_the_body(tmp_path: Path) -> None:
    """A client that sends its whole body before it reads gets to read the answer."""
    read: list[bytes] = []

    async def body() -> AsyncGenerator[bytes]:
        async for piece in _in_pieces(b"one", b"two", b"three"):
            read.append(piece)
            yield piece

    async with _receiver(tmp_path / "data") as receiver:
        answer = await push(receiver.client, body(), content_type="text/plain")
        _assert_failure(answer, 415)
        assert read == [b"one", b"two", b"three"]
        assert "connection" not in answer.headers


class _StalledBody(httpx2.AsyncByteStream):
    """A body whose client sends some pieces and then no more, without going away."""

    def __init__(self, *pieces: bytes) -> None:
        self._pieces = list(pieces)

    def __aiter__(self) -> _StalledBody:
        return self

    async def __anext__(self) -> bytes:
        if not self._pieces:
            await anyio.sleep_forever()
        return self._pieces.pop(0)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limits",
    [
        PushLimits(1, drain_bytes=10),
        PushLimits(1, drain_seconds=0.05),
    ],
)
async def test_an_early_answer_does_not_wait_for_ever(tmp_path: Path, limits: PushLimits) -> None:
    """Past the bound on bytes or on time, the answer closes the connection."""
    async with _receiver(tmp_path / "data", limits) as receiver:
        whole = await push(receiver.client, b"x" * 10)
        _assert_failure(whole, 413)
        assert "connection" not in whole.headers

        request = httpx2.Request(
            "PUT",
            f"http://receiver{path_of()}",
            headers={"content-type": CONTENT_TYPE, "content-length": "1000"},
            stream=_StalledBody(b"x" * 10, b"x"),
        )
        with anyio.fail_after(10):
            cut_off = await receiver.client.send(request)
        _assert_failure(cut_off, 413)
        assert cut_off.headers["connection"] == "close"


# ----------------------------------------------------------------- the rest ---


@pytest.mark.anyio
async def test_health_and_nothing_of_the_frameworks_own(tmp_path: Path) -> None:
    """`GET /healthz` answers, and FastAPI's documentation routes are off."""
    async with _receiver(tmp_path / "data") as receiver:
        health = await receiver.client.get("/healthz")
        assert (health.status_code, health.json()) == (200, {"status": "ok"})
        for path in ("/openapi.json", "/docs", "/redoc", "/healthz/"):
            _assert_failure(await receiver.client.get(path), 404)
        for method in ("POST", "GET", "DELETE"):
            answer = await receiver.client.request(method, path_of())
            _assert_failure(answer, 405)
            assert answer.headers["allow"] == "PUT"


@pytest.mark.anyio
async def test_a_push_to_no_route_is_logged_and_its_body_is_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A client with a wrong endpoint or the old method leaves a trace, and gets its answer."""
    read: list[bytes] = []

    async def body() -> AsyncGenerator[bytes]:
        async for piece in _in_pieces(b"one", b"two"):
            read.append(piece)
            yield piece

    async with _receiver(tmp_path / "data") as receiver:
        lost = await receiver.client.put("/prefix/v1/runs", content=body())
        old = await receiver.client.post(path_of(), content=body())
    _assert_failure(lost, 404)
    _assert_failure(old, 405)
    assert read == [b"one", b"two"] * 2
    lines = [record.getMessage() for record in caplog.records]
    assert any("PUT '/prefix/v1/runs': 404" in line for line in lines)
    assert any(f"POST {path_of()!r}: 405" in line for line in lines)
