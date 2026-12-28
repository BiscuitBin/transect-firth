# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""What `transect-firth serve` is told, and the HTTP server that it runs."""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

import anycorn
import anyio
import anyio.abc
from anycorn.config import Config

from transect_firth.app import PushLimits, create_app
from transect_firth.ledger import LedgerError
from transect_firth.storage import DataDirectoryError, open_storage
from transect_firth.validator import ChildProcessValidator

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from anycorn.typing import ASGIFramework, ASGIReceiveCallable, ASGISendCallable, Scope

ATTEMPT_SECONDS = 30
"""How long Transect's client gives one push by default."""

START_ERRORS = (DataDirectoryError, LedgerError, OSError)
"""What `serve` raises, alone or in an exception group, if the receiver cannot start."""


@dataclass(frozen=True, slots=True)
class ServeSettings:
    """The options of `transect-firth serve`. `max_file_size` is in bytes."""

    data_directory: Path
    host: str
    port: int
    max_file_size: int


def server_config(settings: ServeSettings) -> Config:
    """Build Anycorn's configuration.

    Returns:
        A configuration that listens where `settings` says.
    """
    config = Config()
    host = f"[{settings.host}]" if ":" in settings.host else settings.host
    config.bind = [f"{host}:{settings.port}"]
    # Anycorn closes a connection that is silent for this long. A shorter time would cut
    # off a repeat that pauses but still ends within the client's attempt.
    config.read_timeout = ATTEMPT_SECONDS + 5
    # Long enough for most pushes to finish, and inside Kubernetes' 30 seconds.
    config.graceful_timeout = 20
    config.include_server_header = False
    # Without a handler of Anycorn's own, its lines go where the receiver's go.
    config.errorlog = logging.getLogger("anycorn.error")
    return config


async def serve(
    settings: ServeSettings,
    until: Callable[[], Awaitable[None]],
    *,
    task_status: anyio.abc.TaskStatus[list[str]] = anyio.TASK_STATUS_IGNORED,
) -> None:
    """Accept pushes until `until` returns, then let those under way finish.

    `task_status` is given the URLs it listens on, once it does. A push that outlasts
    `graceful_timeout` is cut off without an answer, but a file that is being given its name
    and its record gets both first.
    """
    async with open_storage(settings.data_directory) as storage:
        app = create_app(
            storage,
            ChildProcessValidator(storage.scratch),
            PushLimits(settings.max_file_size),
        )
        await anycorn.serve(
            _with_plain_lifespan(cast("ASGIFramework", app)),
            server_config(settings),
            shutdown_trigger=until,
            task_status=task_status,
            mode="asgi",
        )


def _with_plain_lifespan(app: ASGIFramework) -> ASGIFramework:
    """Answer the server's lifespan events here, where they mean nothing to the app.

    Starlette takes a cancelled lifespan, which is how Anycorn unwinds when it cannot listen,
    for a failed one, and its error then hides the reason.

    Returns:
        An application that passes every request on to `app`.
    """

    async def wrapped(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        if scope["type"] != "lifespan":
            await app(scope, receive, send)
            return
        await receive()
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.complete"})

    return wrapped
