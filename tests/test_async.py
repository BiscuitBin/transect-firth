# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Async smoke tests verifying the pytest anyio plugin runs on asyncio and trio."""

import anyio
import anyio.lowlevel
import pytest

_BACKEND_CLASSES: dict[str, str] = {
    "asyncio": "AsyncIOBackend",
    "trio": "TrioBackend",
}


def test_anyio_exposes_asyncio_and_trio_backends() -> None:
    """Both asyncio and trio are available backends for the test runner."""
    assert anyio.get_available_backends() == ("asyncio", "trio")


@pytest.mark.anyio
async def test_anyio_task_group_runs_on_backend(anyio_backend_name: str) -> None:
    """The pytest anyio plugin executes async tasks under structured concurrency."""
    seen: list[str] = []

    async def record() -> None:
        await anyio.lowlevel.checkpoint()
        backend_cls = anyio.lowlevel.current_token().backend_class
        seen.append(backend_cls.__name__)

    async with anyio.create_task_group() as tg:
        tg.start_soon(record)

    assert anyio_backend_name in _BACKEND_CLASSES
    assert seen == [_BACKEND_CLASSES[anyio_backend_name]]
