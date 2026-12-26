# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""The layout check: what a valid file may hold, and one file for each broken rule."""

from dataclasses import replace
from typing import TYPE_CHECKING

import duckdb
import pytest

from database_files import (
    FILE_ID,
    OTHER_RUN,
    columns,
    definition_text,
    write_database_file,
)
from transect_firth.layout import BrokenFileError, CheckSettings, check_database_file

if TYPE_CHECKING:
    from pathlib import Path

    from transect_firth.file_id import FileId


def _check(path: Path, file_id: FileId = FILE_ID, memory_limit: str = "256MB") -> None:
    check_database_file(path, file_id, CheckSettings(memory_limit, path.parent / "spill"))


def test_a_file_with_rows_of_two_runs_is_valid_and_is_not_changed(tmp_path: Path) -> None:
    """Two producers, every column type and all three attributions pass."""
    path = write_database_file(tmp_path / "file.duckdb")
    before = path.read_bytes()

    _check(path)

    assert path.read_bytes() == before
    assert not list(tmp_path.glob("*.wal"))


def test_a_file_with_no_data_rows_is_valid(tmp_path: Path) -> None:
    """The layout's tables and the row of `transect.file` are enough."""
    _check(write_database_file(tmp_path / "file.duckdb", rows=False))


@pytest.mark.parametrize(
    "extra",
    [
        "CREATE TABLE ops.not_listed (anything INTEGER)",
        "CREATE TABLE transect.later (anything INTEGER)",
        "ALTER TABLE ops.request_log ADD COLUMN _transect_later VARCHAR",
        "ALTER TABLE ops.request_log ADD COLUMN not_declared STRUCT(a INTEGER)",
        "ALTER TABLE transect.file ADD COLUMN later VARCHAR",
        "ALTER TABLE transect.producers ADD COLUMN later VARCHAR",
        "DELETE FROM ops.request_log; DELETE FROM ops.job_state",
        # Nothing the file defines can stand in for what the check means to call.
        "CREATE MACRO lower(x) AS 'same'; CREATE MACRO count() AS 2",
    ],
)
def test_what_the_layout_does_not_name_is_ignored(tmp_path: Path, extra: str) -> None:
    """Unknown tables, columns and macros, and tables emptied by replacement, all pass."""
    _check(write_database_file(tmp_path / "file.duckdb", then=extra))


def test_an_unknown_definition_key_is_ignored(tmp_path: Path) -> None:
    """A receiver ignores keys of a definition that it does not know."""
    text = definition_text(retention="30d")
    _check(write_database_file(tmp_path / "file.duckdb", request_log_definition=text))


def test_names_that_need_quoting_are_checked(tmp_path: Path) -> None:
    """A keyword, a quote and a space in names reach the right table and columns."""
    text = definition_text(
        columns=columns({'a "b"': "integer"}),
        key=['a "b"'],
        kind="keyed_state",
        tenant_levels=["order"],
    ).replace("'", "''")
    table = """
        CREATE SCHEMA "select";
        CREATE TABLE "select"."from where" (
            _transect_run_id UUID, _transect_position BIGINT,
            _transect_observed_time TIMESTAMPTZ, _transect_attribution VARCHAR,
            _transect_tenant_order VARCHAR, "a ""b\""" BIGINT
        );
        INSERT INTO transect.tables VALUES ('select', 'from where', 'DEFINITION');
        INSERT INTO "select"."from where"
            VALUES (getvariable('writer'), 9, now(), 'attributed', 'acme', 1);
    """
    table = table.replace("DEFINITION", text)
    _check(write_database_file(tmp_path / "valid.duckdb", then=table))

    slot_twice = """
        INSERT INTO "select"."from where"
            VALUES (getvariable('writer'), 10, now(), 'attributed', 'acme', 1);
    """
    with pytest.raises(BrokenFileError, match="two rows for one keyed slot"):
        _check(write_database_file(tmp_path / "broken.duckdb", then=table + slot_twice))


@pytest.mark.parametrize(
    ("then", "reason"),
    [
        # transect.file
        ("DROP TABLE transect.file", "there is no table transect.file"),
        ("DELETE FROM transect.file", "does not have exactly one row"),
        ("INSERT INTO transect.file FROM transect.file", "does not have exactly one row"),
        ("UPDATE transect.file SET layout_version = 2", "layout version is 2"),
        ("UPDATE transect.file SET layout_version = NULL", "layout version is None"),
        ("UPDATE transect.file SET run_id = NULL", "from run None"),
        ("UPDATE transect.file SET file_number = NULL", "is number None"),
        (
            "ALTER TABLE transect.file ALTER run_id TYPE VARCHAR",
            r"transect\.file\.run_id is VARCHAR, not UUID",
        ),
        (
            (
                "DROP TABLE transect.file; CREATE VIEW transect.file AS SELECT 1::INTEGER"
                " AS layout_version, uuid() AS run_id, 1::BIGINT AS file_number"
            ),
            "there is no table transect.file",
        ),
        # transect.producers
        ("DROP TABLE transect.producers", "there is no table transect.producers"),
        (
            "ALTER TABLE transect.producers DROP host",
            "transect.producers has no column host",
        ),
        (
            "INSERT INTO transect.producers (service) VALUES ('s')",
            "a producer has no run id",
        ),
        ("UPDATE transect.producers SET service = NULL", "a producer has no service"),
        (
            "INSERT INTO transect.producers (run_id, service) VALUES (getvariable('other'), 's')",
            "two producers have one run id",
        ),
        # transect.tables
        ("DROP TABLE transect.tables", "there is no table transect.tables"),
        ("UPDATE transect.tables SET definition = NULL", "transect.tables has a NULL"),
        ("INSERT INTO transect.tables FROM transect.tables", "names one table twice"),
        ("DROP TABLE ops.request_log", "there is no table ops.request_log"),
        # The columns of a data table
        (
            "ALTER TABLE ops.request_log DROP _transect_position",
            "ops.request_log has no column _transect_position",
        ),
        ("ALTER TABLE ops.request_log DROP ms", "ops.request_log has no column ms"),
        (
            "ALTER TABLE ops.request_log ALTER status TYPE VARCHAR",
            r"ops\.request_log\.status is VARCHAR, not BIGINT",
        ),
        (
            "ALTER TABLE ops.request_log DROP _transect_tenant_env",
            "ops.request_log has no column _transect_tenant_env",
        ),
        (
            "ALTER TABLE ops.request_log ADD COLUMN _transect_tenant_team VARCHAR",
            "_transect_tenant_team for no tenant level",
        ),
        (
            "ALTER TABLE ops.every_type ADD COLUMN _transect_tenant_org VARCHAR",
            "_transect_tenant_org for no tenant level",
        ),
        # The rows of a data table
        (
            "UPDATE ops.request_log SET _transect_run_id = NULL",
            "a row with no _transect_run_id",
        ),
        (
            "UPDATE ops.request_log SET _transect_position = NULL",
            "a row with no _transect_position",
        ),
        (
            "UPDATE ops.request_log SET _transect_observed_time = NULL",
            "a row with no _transect_observed_time",
        ),
        (
            "UPDATE ops.request_log SET _transect_attribution = NULL",
            "a row with no _transect_attribution",
        ),
        (
            "DELETE FROM transect.producers WHERE run_id = getvariable('other')",
            "a row whose run has no producer",
        ),
        (
            "UPDATE ops.request_log SET _transect_position = 0 WHERE _transect_position = 2",
            "a row with a position below 1",
        ),
        (
            "INSERT INTO ops.request_log FROM ops.request_log",
            "two rows of one run have one position",
        ),
        (
            # The writer's run has position 5 in ops.job_state too.
            "UPDATE ops.every_type SET _transect_position = 5",
            "two rows of one run have one position",
        ),
        (
            (
                "INSERT INTO ops.request_log VALUES"
                " (getvariable('writer'), 9, now(), 'untenanted', NULL, NULL, '/', 1, 1)"
            ),
            "ops.request_log has a row with a wrong attribution",
        ),
        (
            "UPDATE ops.every_type SET _transect_attribution = 'attributed'",
            "ops.every_type has a row with a wrong attribution",
        ),
        (
            (
                "INSERT INTO ops.request_log VALUES"
                " (getvariable('writer'), 9, now(), 'attributed', 'acme', NULL, '/', 1, 1)"
            ),
            "tenant levels do not match its attribution",
        ),
        (
            (
                "INSERT INTO ops.request_log VALUES"
                " (getvariable('writer'), 9, now(), 'unattributed', NULL, 'prod', '/', 1, 1)"
            ),
            "tenant levels do not match its attribution",
        ),
        # One row for each keyed slot, whichever run wrote it
        (
            (
                "INSERT INTO ops.job_state VALUES"
                " (getvariable('other'), 9, now(), 'attributed', 'acme', 7, 'late')"
            ),
            "ops.job_state has two rows for one keyed slot",
        ),
        (
            (
                "INSERT INTO ops.job_state VALUES"
                " (getvariable('writer'), 9, now(), 'unattributed', NULL, 7, 'late')"
            ),
            "ops.job_state has two rows for one keyed slot",
        ),
    ],
)
def test_each_broken_rule_is_found(tmp_path: Path, then: str, reason: str) -> None:
    """A file that breaks one rule fails, and the message names the rule."""
    path = write_database_file(tmp_path / "file.duckdb", then=then)
    with pytest.raises(BrokenFileError, match=reason):
        _check(path)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("{", "is not JSON"),
        ("[]", "is not a JSON object"),
        *(
            (definition_text(**{name: None}), f"has no '{name}'")
            for name in ("columns", "key", "kind", "tenant_levels", "tenant_scope")
        ),
        (definition_text().replace('"component"', '"was_component"'), "has no 'component'"),
        (definition_text(component={"name": "x"}), "malformed 'component'"),
        (definition_text(component="x"), "malformed 'component'"),
        (definition_text(columns={}), "malformed 'columns'"),
        (definition_text(columns=["path"]), "malformed 'columns'"),
        (definition_text(columns=[{"required": True, "type": "text"}]), "malformed 'columns'"),
        (definition_text(columns=columns({"path": "varchar"})), "unknown type 'varchar'"),
        (definition_text(columns=columns({"path": "text"}) * 2), "declares column 'path' twice"),
        (definition_text(key="path"), "malformed 'key'"),
        (definition_text(key=["path"] * 2, kind="keyed_state"), "names one of its 'key' twice"),
        (definition_text(key=["absent"], kind="keyed_state"), "not a declared column"),
        (definition_text(key=["path"]), "a key that its kind forbids"),
        (definition_text(kind="keyed_state"), "a key that its kind forbids"),
        (definition_text(kind="snapshot"), "unknown 'kind'"),
        (definition_text(tenant_scope="tenant_free"), "levels that its scope forbids"),
        (definition_text(tenant_levels=[]), "levels that its scope forbids"),
        (definition_text(tenant_scope="shared"), "unknown 'tenant_scope'"),
    ],
)
def test_each_broken_definition_is_found(tmp_path: Path, text: str, reason: str) -> None:
    """A definition without its six keys in their shapes fails, naming its table."""
    path = write_database_file(tmp_path / "file.duckdb", request_log_definition=text)
    with pytest.raises(BrokenFileError, match=f"the definition of ops.request_log.*{reason}"):
        _check(path)


def test_a_file_pushed_under_another_name_is_broken(tmp_path: Path) -> None:
    """The run id and the file number inside must be those of the path."""
    path = write_database_file(tmp_path / "file.duckdb")
    with pytest.raises(BrokenFileError, match="not the run pushed"):
        _check(path, replace(FILE_ID, run_id=OTHER_RUN))
    with pytest.raises(BrokenFileError, match="not the number pushed"):
        _check(path, replace(FILE_ID, file_number=2))


@pytest.mark.parametrize("size", [0, 100, 20_000])
def test_an_unreadable_file_is_broken(tmp_path: Path, size: int) -> None:
    """Bytes that are no DuckDB database, and a database cut short, are broken files."""
    whole = write_database_file(tmp_path / "file.duckdb").read_bytes()
    (tmp_path / "short.duckdb").write_bytes(whole[:size])
    (tmp_path / "noise.duckdb").write_bytes(b"not a database" * 1000)
    for name in ("short.duckdb", "noise.duckdb"):
        with pytest.raises(BrokenFileError, match="DuckDB cannot read the file"):
            _check(tmp_path / name)


def test_running_out_of_memory_is_not_a_broken_file(tmp_path: Path) -> None:
    """A check with too little memory says so instead of blaming the file."""
    path = write_database_file(tmp_path / "file.duckdb")
    with pytest.raises(duckdb.OutOfMemoryException):
        _check(path, memory_limit="100kB")
