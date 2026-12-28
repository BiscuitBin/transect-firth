# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Real DuckDB database files in layout version 1, built as Transect's client writes them.

The layout is Transect's (`BiscuitBin/transect` at `0902c4d7`, ticket 45, "Layout version
1"). `write_database_file` gives a valid file; extra SQL makes a broken one from it.
"""

import json
from typing import TYPE_CHECKING
from uuid import UUID

import duckdb

from transect_firth.file_id import FileId

if TYPE_CHECKING:
    from pathlib import Path

WRITER_RUN = UUID("0192f3a1-7c2e-7b10-9a41-5d2f8e6c0b17")
OTHER_RUN = UUID("0192f3a0-9100-7a00-8001-2b4c6d8e0f10")
FILE_ID = FileId(WRITER_RUN, 1)

SEVEN_TYPES = {
    "yes": "boolean",
    "count": "integer",
    "ratio": "float",
    "name": "text",
    "raw": "bytes",
    "seen_at": "timestamp",
    "doc": "json",
}

_LAYOUT = """
CREATE SCHEMA transect;
CREATE TABLE transect.file (layout_version INTEGER, run_id UUID, file_number BIGINT);
CREATE TABLE transect.tables (namespace VARCHAR, name VARCHAR, definition VARCHAR);
CREATE TABLE transect.producers (
    run_id UUID, service VARCHAR, host VARCHAR, process VARCHAR, pid BIGINT, parent_run_id UUID
);
CREATE SCHEMA ops;
CREATE TABLE ops.request_log (
    _transect_run_id UUID, _transect_position BIGINT, _transect_observed_time TIMESTAMPTZ,
    _transect_attribution VARCHAR, _transect_tenant_org VARCHAR, _transect_tenant_env VARCHAR,
    path VARCHAR, status BIGINT, ms DOUBLE
);
CREATE TABLE ops.job_state (
    _transect_run_id UUID, _transect_position BIGINT, _transect_observed_time TIMESTAMPTZ,
    _transect_attribution VARCHAR, _transect_tenant_org VARCHAR, job BIGINT, status VARCHAR
);
CREATE TABLE ops.every_type (
    _transect_run_id UUID, _transect_position BIGINT, _transect_observed_time TIMESTAMPTZ,
    _transect_attribution VARCHAR,
    yes BOOLEAN, count BIGINT, ratio DOUBLE, name VARCHAR, raw BLOB,
    seen_at TIMESTAMPTZ, doc VARCHAR
);
"""

# Two runs wrote rows, and the variables `writer` and `other` hold their ids. The writer's
# run names the file; the other is a second producer.
_ROWS = """
INSERT INTO transect.producers VALUES
    (getvariable('writer'), 'billing-worker', 'billing-7c9f', 'ingest_task', 4821,
        getvariable('other')),
    (getvariable('other'), 'billing-worker', NULL, NULL, NULL, NULL);
INSERT INTO ops.request_log VALUES
    (getvariable('writer'), 1, '2026-12-08 10:00:00.10+00', 'attributed', 'acme', 'prod',
        '/a', 200, 12.5),
    (getvariable('writer'), 2, '2026-12-08 10:00:00.31+00', 'unattributed', NULL, NULL,
        '/b', 500, NULL),
    (getvariable('other'), 1, '2026-12-08 10:00:00.40+00', 'attributed', 'acme', 'prod',
        '/a', 200, 9.0);
INSERT INTO ops.job_state VALUES
    (getvariable('writer'), 5, '2026-12-08 10:00:01.02+00', 'attributed', 'acme', 7, 'done'),
    (getvariable('other'), 2, '2026-12-08 10:00:01.03+00', 'attributed', 'other', 7, 'done'),
    (getvariable('other'), 3, '2026-12-08 10:00:01.04+00', 'unattributed', NULL, 7, 'done');
INSERT INTO ops.every_type VALUES
    (getvariable('writer'), 6, '2026-12-08 10:00:02+00', 'untenanted',
        true, 1, 0.5, 'one', 'ab'::BLOB, '2026-12-08 10:00:02+00', '{"a":[true,null]}');
"""


def definition_text(**changes: object) -> str:
    """Write a definition's JSON text: `ops.request_log`'s, with `changes` made to its keys.

    Returns:
        The text, with sorted keys and no spaces, as the client writes it. A change to
        `None` for any key but `component` leaves that key out.
    """
    definition: dict[str, object] = {
        "columns": columns({"path": "text", "status": "integer", "ms": "float"}),
        "component": {"name": "acme_http_client", "version": "2.3.1"},
        "key": [],
        "kind": "time_series",
        "tenant_levels": ["org", "env"],
        "tenant_scope": "tenant_scoped",
    } | changes
    kept = {
        name: value
        for name, value in definition.items()
        if value is not None or name == "component"
    }
    return json.dumps(kept, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def columns(types: dict[str, str]) -> list[dict[str, object]]:
    """Give the `columns` of a definition.

    Returns:
        One object for each column.
    """
    return [{"name": name, "required": False, "type": type_} for name, type_ in types.items()]


def write_database_file(
    path: Path,
    file_id: FileId = FILE_ID,
    *,
    rows: bool = True,
    then: str = "",
    request_log_definition: str | None = None,
) -> Path:
    """Write a closed database file for `file_id`, valid unless `then` breaks it.

    With `rows` it holds rows of two runs in three tables: a time series, a keyed state
    table and a tenant-free table with a column of every type. Without, it holds the
    layout's tables and nothing in them but the row of `transect.file`. `then` is SQL to
    run last; in it, `getvariable('writer')` and `getvariable('other')` are the run ids.

    Returns:
        `path`.
    """
    with duckdb.connect(path) as connection:
        connection.execute("SET VARIABLE writer = ?", [WRITER_RUN])
        connection.execute("SET VARIABLE other = ?", [OTHER_RUN])
        connection.execute(_LAYOUT)
        connection.execute(
            "INSERT INTO transect.file VALUES (1, ?, ?)", [file_id.run_id, file_id.file_number]
        )
        if rows:
            connection.execute(_ROWS)
            connection.executemany(
                "INSERT INTO transect.tables VALUES ('ops', ?, ?)",
                [
                    ("request_log", request_log_definition or definition_text()),
                    (
                        "job_state",
                        definition_text(
                            columns=columns({"job": "integer", "status": "text"}),
                            component=None,
                            key=["job"],
                            kind="keyed_state",
                            tenant_levels=["org"],
                        ),
                    ),
                    (
                        "every_type",
                        definition_text(
                            columns=columns(SEVEN_TYPES),
                            component={"name": "app", "version": None},
                            tenant_levels=[],
                            tenant_scope="tenant_free",
                        ),
                    ),
                ],
            )
        if then:
            connection.execute(then)
    return path
