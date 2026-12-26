# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The check that a pushed file is a DuckDB database that keeps layout version 1.

Transect owns the layout (`BiscuitBin/transect` at `0902c4d7`, ticket 45, "Layout version
1"). This module only reads: it runs in a child process of its own, because a damaged file
can crash DuckDB or make it allocate without limit.
"""

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

import duckdb

from transect_firth.definition import COLUMN_TYPES, DefinitionError, TableDefinition

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

    from transect_firth.file_id import FileId

LAYOUT_VERSION = 1

_TENANT_PREFIX = "_transect_tenant_"
_ENVELOPE = {
    "file": {"layout_version": "INTEGER", "run_id": "UUID", "file_number": "BIGINT"},
    "tables": {"namespace": "VARCHAR", "name": "VARCHAR", "definition": "VARCHAR"},
    "producers": {
        "run_id": "UUID",
        "service": "VARCHAR",
        "host": "VARCHAR",
        "process": "VARCHAR",
        "pid": "BIGINT",
        "parent_run_id": "UUID",
    },
}
_ROW_COLUMNS = {
    "_transect_run_id": "UUID",
    "_transect_position": "BIGINT",
    "_transect_observed_time": "TIMESTAMP WITH TIME ZONE",
    "_transect_attribution": "VARCHAR",
}


class BrokenFileError(Exception):
    """The file cannot be read, or breaks a rule of the layout. The message says which."""


@dataclass(frozen=True, slots=True)
class CheckSettings:
    """What DuckDB may use for one check: memory, and a directory to spill into."""

    memory_limit: str
    spill_directory: Path


def check_database_file(path: Path, file_id: FileId, settings: CheckSettings) -> None:
    """Check that the file at `path` holds what a push of `file_id` must hold.

    Tables, columns and definition keys that layout version 1 does not name are ignored.
    The file is not changed.

    Raises:
        BrokenFileError: If DuckDB cannot read the file, or it breaks the layout.
        duckdb.OutOfMemoryException: If the check needs more than `settings` allows, which
            says nothing about the file.
    """
    connection = duckdb.connect(
        ":memory:",
        config={
            "threads": 1,
            "memory_limit": settings.memory_limit,
            "temp_directory": str(settings.spill_directory),
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
        },
    )
    with connection:
        try:
            _PushedFile(connection, path).check(file_id)
        except duckdb.OutOfMemoryException:
            raise
        except duckdb.Error as error:
            msg = f"DuckDB cannot read the file: {error}"
            raise BrokenFileError(msg) from error


class _PushedFile:
    """The file under check, attached read-only beside an empty in-memory database.

    Every table is named in full, so nothing the file defines (a view, a macro, a schema)
    can stand in for what the check means to read.
    """

    def __init__(self, connection: duckdb.DuckDBPyConnection, path: Path) -> None:
        self._connection = connection
        connection.execute(f"ATTACH {_literal(str(path))} AS pushed (TYPE duckdb, READ_ONLY)")
        connection.execute("SET enable_external_access = false")
        connection.execute("SET lock_configuration = true")
        self._tables = self._read_catalog()

    def check(self, file_id: FileId) -> None:
        for name, columns in _ENVELOPE.items():
            self._check_columns("transect", name, columns)
        self._check_file_row(file_id)
        self._check_producers()
        definitions = self._definitions()
        for namespace, name, definition in definitions:
            self._check_table(namespace, name, definition)
        self._check_positions([(namespace, name) for namespace, name, _ in definitions])

    def _read_catalog(self) -> Mapping[tuple[str, str], Mapping[str, str]]:
        """Read the file's tables, views left out.

        Returns:
            For each `(schema, table)`, its columns' types by lower-case name: DuckDB
            matches names without regard to case.
        """
        tables: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
        for schema, table, column, data_type in self._connection.execute(
            "SELECT schema_name, table_name, column_name, data_type"
            " FROM duckdb_columns() JOIN duckdb_tables()"
            " USING (database_name, schema_name, table_name)"
            " WHERE database_name = 'pushed'"
        ).fetchall():
            tables[schema.lower(), table.lower()][column.lower()] = data_type
        return tables

    def _check_columns(self, schema: str, table: str, expected: Mapping[str, str]) -> None:
        actual = self._tables.get((schema.lower(), table.lower()))
        _require(actual is not None, f"there is no table {schema}.{table}")
        for column, data_type in expected.items():
            found = (actual or {}).get(column.lower())
            _require(found is not None, f"{schema}.{table} has no column {column}")
            _require(
                found == data_type,
                f"{schema}.{table}.{column} is {found}, not {data_type}",
            )

    def _check_file_row(self, file_id: FileId) -> None:
        rows = self._connection.execute(
            "SELECT layout_version, run_id, file_number FROM pushed.transect.file LIMIT 2"
        ).fetchall()
        _require(len(rows) == 1, "transect.file does not have exactly one row")
        version, run_id, file_number = rows[0]
        _require(version == LAYOUT_VERSION, f"the layout version is {version}, not 1")
        _require(run_id == file_id.run_id, f"the file is from run {run_id}, not the run pushed")
        _require(
            file_number == file_id.file_number,
            f"the file is number {file_number}, not the number pushed",
        )

    def _check_producers(self) -> None:
        table = "pushed.transect.producers"
        self._forbid(table, "WHERE run_id IS NULL", "a producer has no run id")
        self._forbid(table, "WHERE service IS NULL", "a producer has no service")
        self._forbid(table, "GROUP BY run_id HAVING count(*) > 1", "two producers have one run id")

    def _definitions(self) -> list[tuple[str, str, TableDefinition]]:
        table = "pushed.transect.tables"
        self._forbid(
            table,
            "WHERE namespace IS NULL OR name IS NULL OR definition IS NULL",
            "a row of transect.tables has a NULL",
        )
        self._forbid(
            table,
            "GROUP BY lower(namespace), lower(name) HAVING count(*) > 1",
            "transect.tables names one table twice",
        )
        definitions = []
        for namespace, name, text in self._connection.execute(
            "SELECT namespace, name, definition FROM pushed.transect.tables ORDER BY ALL"
        ).fetchall():
            try:
                definitions.append((namespace, name, TableDefinition.parse(text)))
            except DefinitionError as error:
                msg = f"the definition of {namespace}.{name} {error}"
                raise BrokenFileError(msg) from error
        return definitions

    def _check_table(self, namespace: str, name: str, definition: TableDefinition) -> None:
        levels = {f"{_TENANT_PREFIX}{level}": "VARCHAR" for level in definition.tenant_levels}
        declared = {column: COLUMN_TYPES[type_] for column, type_ in definition.columns.items()}
        self._check_columns(namespace, name, _ROW_COLUMNS | levels | declared)
        level_names = {level.lower() for level in levels}
        for column in self._tables[namespace.lower(), name.lower()]:
            _require(
                not column.startswith(_TENANT_PREFIX) or column in level_names,
                f"{namespace}.{name} has a column {column} for no tenant level",
            )

        table = _data_table(namespace, name)
        for tail, problem in _row_rules(definition, list(levels)):
            self._forbid(table, tail, f"{namespace}.{name} has {problem}")

    def _check_positions(self, tables: list[tuple[str, str]]) -> None:
        """Check that no run holds a position twice, whichever tables hold it."""
        if tables:
            rows = " UNION ALL ".join(
                f"SELECT _transect_run_id, _transect_position FROM {_data_table(*table)}"  # ruff: ignore[hardcoded-sql-expression]  names are quoted by _identifier
                for table in tables
            )
            tail = "GROUP BY _transect_run_id, _transect_position HAVING count(*) > 1"
            self._forbid(f"({rows})", tail, "two rows of one run have one position")

    def _forbid(self, table: str, tail: str, problem: str) -> None:
        """Fail with `problem` if any row of `table` is left by the query's `tail`."""
        query = f"SELECT 1 FROM {table} {tail} LIMIT 1"  # ruff: ignore[hardcoded-sql-expression]  names are quoted by _identifier; values never enter a query
        _require(not self._connection.execute(query).fetchall(), problem)


def _row_rules(definition: TableDefinition, levels: list[str]) -> Iterable[tuple[str, str]]:
    """Give each rule on a data table's rows as the query tail that finds a broken one.

    Yields:
        The tail of a query over the table, and what a row it leaves means.
    """
    for column in _ROW_COLUMNS:
        yield f"WHERE {column} IS NULL", f"a row with no {column}"
    yield (
        "WHERE _transect_run_id NOT IN (SELECT run_id FROM pushed.transect.producers)",
        "a row whose run has no producer",
    )
    yield "WHERE _transect_position < 1", "a row with a position below 1"
    allowed = "'attributed', 'unattributed'" if levels else "'untenanted'"
    yield f"WHERE _transect_attribution NOT IN ({allowed})", "a row with a wrong attribution"
    for level in map(_identifier, levels):
        yield (
            f"WHERE (_transect_attribution = 'attributed') = ({level} IS NULL)",
            "a row whose tenant levels do not match its attribution",
        )
    if definition.key:
        # GROUP BY puts NULLs together, as the layout does with the levels of
        # unattributed rows. The run is left out: a slot is one slot whoever wrote it.
        slot = ["_transect_attribution", *map(_identifier, [*levels, *definition.key])]
        yield f"GROUP BY {', '.join(slot)} HAVING count(*) > 1", "two rows for one keyed slot"


def _require(holds: object, problem: str) -> None:
    if not holds:
        raise BrokenFileError(problem)


def _data_table(namespace: str, name: str) -> str:
    return f"pushed.{_identifier(namespace)}.{_identifier(name)}"


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"
