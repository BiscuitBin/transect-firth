# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The receiver's HTTP application: the push route and the health check.

Transect owns the push contract (`BiscuitBin/transect` at `0902c4d7`, ticket 45, "The
request as chosen"). An answer is a confirmation (201 or 200), the one refusal (422), or an
ordinary failure, after which the client keeps the file and pushes it again.
"""

import hashlib
import logging
import re
from contextlib import aclosing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from typing import TYPE_CHECKING
from uuid import UUID

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from transect_firth.file_id import MAX_FILE_NUMBER, FileId
from transect_firth.ledger import LedgerError
from transect_firth.validator import FileCheckError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

    from transect_firth.ledger import StoredFile
    from transect_firth.storage import Storage
    from transect_firth.validator import DuckDBValidator

FORMAT = "application/vnd.transect.duckdb"

_LOG = logging.getLogger(__name__)

_RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_DECIMAL = re.compile(r"0*([0-9]{1,19})")


@dataclass(frozen=True, slots=True)
class PushLimits:
    """What one push may cost.

    `drain_bytes` and `drain_seconds` bound how much of a body is read only so that the
    client, which is still sending it, gets to read an answer that is already decided.
    """

    max_file_size: int
    drain_bytes: int = 64 * 1024**2
    drain_seconds: float = 15


@dataclass(frozen=True, slots=True)
class _Answer:
    status: int
    content: dict[str, object]
    # Said in the log only: it may quote the file or name paths.
    detail: str = ""


class _BodyLengthError(Exception):
    """The body is not the `Content-Length` bytes the client said it would be."""


class _Body:
    """A push's body as it arrives: exactly `declared` bytes, or a `_BodyLengthError`."""

    def __init__(self, pieces: AsyncGenerator[bytes], declared: int) -> None:
        self.declared = declared
        self._pieces = pieces
        self._received = 0

    def __aiter__(self) -> _Body:
        return self

    async def __anext__(self) -> bytes:
        try:
            piece = await anext(self._pieces)
        except ClientDisconnect as error:
            msg = f"the body broke off after {self._received} of {self.declared} bytes"
            raise _BodyLengthError(msg) from error
        except StopAsyncIteration:
            if self._received != self.declared:
                msg = f"the body has {self._received} bytes, not {self.declared}"
                raise _BodyLengthError(msg) from None
            raise
        self._received += len(piece)
        if self._received > self.declared:
            msg = f"the body has more than {self.declared} bytes"
            raise _BodyLengthError(msg)
        return piece


class _PushRoute:
    """Answers `PUT /v1/runs/{run_id}/files/{file_number}`, in the contract's order."""

    def __init__(self, storage: Storage, validator: DuckDBValidator, limits: PushLimits) -> None:
        self._storage = storage
        self._validator = validator
        self._limits = limits
        self._storing: set[FileId] = set()

    async def push(self, request: Request, run_id: str, file_number: str) -> JSONResponse:
        """Answer one push.

        Returns:
            The answer, once as much of the body is read as the client needs to see it.
        """
        async with aclosing(request.stream()) as pieces:
            answer = await self._answer(request, run_id, file_number, pieces)
            return await self._send(request, answer, pieces)

    async def refuse_route(self, request: Request, error: Exception) -> JSONResponse:
        """Answer a request that matches no route, or a route with another method.

        A push sent to a wrong endpoint or with a wrong method ends here.

        Returns:
            An ordinary failure, sent as one to a push is.
        """
        status, headers = 500, None
        if isinstance(error, HTTPException):
            status, headers = error.status_code, error.headers
        async with aclosing(request.stream()) as pieces:
            answer = _failure(status, "the method and the path name nothing here")
            return await self._send(request, answer, pieces, headers)

    async def _send(
        self,
        request: Request,
        answer: _Answer,
        pieces: AsyncGenerator[bytes],
        headers: Mapping[str, str] | None = None,
    ) -> JSONResponse:
        """Read what the client needs to have sent, and log the answer.

        Returns:
            The response.
        """
        closing = {} if await self._drain(pieces) else {"Connection": "close"}
        confirmed = answer.status in {200, 201}
        _LOG.log(
            logging.INFO if confirmed else logging.WARNING,
            "%s %.150r: %d %r",
            *(request.method, request.url.path, answer.status, answer.detail or answer.content),
        )
        return JSONResponse(answer.content, answer.status, {**(headers or {}), **closing})

    async def _answer(
        self, request: Request, run_id: str, file_number: str, pieces: AsyncGenerator[bytes]
    ) -> _Answer:
        checked = self._check_request(request, run_id, file_number)
        if isinstance(checked, _Answer):
            return checked
        file_id, declared = checked
        try:
            return await self._store_or_compare(file_id, _Body(pieces, declared))
        except _BodyLengthError as error:
            return _failure(400, str(error))
        except FileCheckError as error:
            return _failure(500, "the file did not pass the check of layout version 1", error)
        except (OSError, LedgerError) as error:
            return _failure(500, "the receiver could not store the file", error)

    def _check_request(
        self, request: Request, run_id: str, file_number: str
    ) -> tuple[FileId, int] | _Answer:
        """Check what can be known before the body is read.

        Returns:
            The file pushed and the length of its body, or an ordinary failure.
        """
        file_id = _parse_file_id(run_id, file_number)
        if file_id is None:
            return _failure(404, "the path does not name a run id and a file number")
        if not _is_known_format(request.headers.getlist("content-type")):
            return _failure(415, f"the content type is not {FORMAT}; version=1")
        if file_id in self._storing:
            return _failure(503, "this file is still being stored")
        declared = _DECIMAL.fullmatch(request.headers.get("content-length", ""))
        if declared is None:
            return _failure(411, "a push needs its Content-Length")
        return file_id, int(declared[1])

    async def _store_or_compare(self, file_id: FileId, body: _Body) -> _Answer:
        # Held from before the lookup, so that no two pushes both find no record. A repeat
        # lets go again: it writes nothing, and what it compares with never changes.
        self._storing.add(file_id)
        try:
            stored = await self._storage.ledger.find(file_id)
            if stored is None:
                return await self._store(file_id, body)
        finally:
            self._storing.discard(file_id)
        return await _compare(file_id, stored, body)

    async def _store(self, file_id: FileId, body: _Body) -> _Answer:
        if body.declared > self._limits.max_file_size:
            return _failure(413, f"the file is larger than {self._limits.max_file_size} bytes")
        async with self._storage.files.stage(body) as staged:
            await self._validator.validate(staged.path, file_id)
            await self._storage.keep(file_id, staged, datetime.now(UTC))
        return _confirmation(201, file_id)

    async def _drain(self, pieces: AsyncGenerator[bytes]) -> bool:
        """Read what is left of a body, so that the client can read the answer.

        A server that closes a connection with bytes unread resets it, and the client may
        lose the answer (RFC 9112 section 9.6).

        Returns:
            Whether the body ended within the limits. If not, the connection must close.
        """
        left = self._limits.drain_bytes
        with anyio.move_on_after(self._limits.drain_seconds), suppress(ClientDisconnect):
            async for piece in pieces:
                left -= len(piece)
                if left < 0:
                    return False
            return True
        return False


async def _compare(file_id: FileId, stored: StoredFile, body: _Body) -> _Answer:
    """Answer a repeat from the hash of its whole body, storing nothing.

    Returns:
        A confirmation, or the refusal if the bytes differ from the stored file's.
    """
    body_hash = hashlib.sha256()
    async for piece in body:
        body_hash.update(piece)
    if stored.sha256 is None or stored.sha256 == body_hash.digest():
        return _confirmation(200, file_id)
    return _Answer(
        422,
        {
            "refused": True,
            "run_id": str(file_id.run_id),
            "file": file_id.file_number,
            "reason": "the repeat's bytes differ from the stored file",
        },
    )


def _confirmation(status: int, file_id: FileId) -> _Answer:
    return _Answer(
        status,
        {"confirmed": True, "run_id": str(file_id.run_id), "file": file_id.file_number},
    )


def _failure(status: int, problem: str, error: Exception | None = None) -> _Answer:
    """Build an ordinary failure, which is neither a confirmation nor a refusal.

    Returns:
        The answer. `error` is for the log.
    """
    return _Answer(status, {"error": problem}, f"{problem}: {error}" if error else "")


def _parse_file_id(run_id: str, file_number: str) -> FileId | None:
    """Read a file's name from the parts of the path.

    Returns:
        The file, or `None` unless the run id is a lower-case UUID with hyphens and the
        file number an ASCII decimal in range. Leading zeros are dropped.
    """
    decimal = _DECIMAL.fullmatch(file_number)
    if _RUN_ID.fullmatch(run_id) is None or decimal is None:
        return None
    number = int(decimal[1])
    return FileId(UUID(run_id), number) if 1 <= number <= MAX_FILE_NUMBER else None


def _is_known_format(content_types: list[str]) -> bool:
    """Tell whether a push says once, and only once, that it is in layout version 1.

    Returns:
        Whether it does.
    """
    if len(content_types) != 1:
        return False
    header = Message()
    header["Content-Type"] = content_types[0]
    versions = [value for name, value in header.get_params([]) if name.lower() == "version"]
    return header.get_content_type() == FORMAT and versions == ["1"]


def create_app(storage: Storage, validator: DuckDBValidator, limits: PushLimits) -> FastAPI:
    """Build the application, with none of FastAPI's own routes and redirects.

    Returns:
        The ASGI application. Only one may use `storage` at a time.
    """
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)
    route = _PushRoute(storage, validator, limits)
    app.add_api_route(
        "/v1/runs/{run_id}/files/{file_number}",
        route.push,
        methods=["PUT"],
        response_model=None,
    )
    app.add_api_route("/healthz", _health, methods=["GET"])
    app.add_exception_handler(HTTPException, route.refuse_route)
    return app


async def _health() -> dict[str, str]:  # ruff: ignore[unused-async]  a plain function would take a worker thread
    return {"status": "ok"}
