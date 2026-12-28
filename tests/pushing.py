# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""A push as Transect's client sends it, and the answers its contract gives."""

from typing import TYPE_CHECKING

from database_files import FILE_ID

if TYPE_CHECKING:
    from collections.abc import AsyncIterable

    import httpx2

    from transect_firth.file_id import FileId

CONTENT_TYPE = "application/vnd.transect.duckdb; version=1"


def path_of(file_id: FileId = FILE_ID) -> str:
    """Name a file as the push URL does.

    Returns:
        The path of the URL.
    """
    return f"/v1/runs/{file_id.run_id}/files/{file_id.file_number}"


async def push(
    client: httpx2.AsyncClient,
    body: bytes | AsyncIterable[bytes],
    path: str = path_of(),
    **headers: str,
) -> httpx2.Response:
    """Push a body. A header is named by a keyword, as in `content_length="3"`.

    Returns:
        The receiver's answer.
    """
    sent = {"content-type": CONTENT_TYPE} | {
        name.replace("_", "-"): value for name, value in headers.items()
    }
    return await client.put(path, content=body, headers=sent)


def confirmation(file_id: FileId = FILE_ID) -> dict[str, object]:
    """Give the body of a confirmation.

    Returns:
        The JSON object.
    """
    return {"confirmed": True, "run_id": str(file_id.run_id), "file": file_id.file_number}


def refusal(file_id: FileId = FILE_ID) -> dict[str, object]:
    """Give the body of the one refusal.

    Returns:
        The JSON object.
    """
    return {
        "refused": True,
        "run_id": str(file_id.run_id),
        "file": file_id.file_number,
        "reason": "the repeat's bytes differ from the stored file",
    }
