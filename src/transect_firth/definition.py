# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""A table's definition in `transect.tables`, read from its JSON text."""

import json
from dataclasses import dataclass

COLUMN_TYPES = {
    "boolean": "BOOLEAN",
    "integer": "BIGINT",
    "float": "DOUBLE",
    "text": "VARCHAR",
    "bytes": "BLOB",
    "timestamp": "TIMESTAMP WITH TIME ZONE",
    "json": "VARCHAR",
}
"""The seven declared types, and how DuckDB names the type each is stored as."""


class DefinitionError(Exception):
    """A definition does not say what layout version 1 needs it to say."""


@dataclass(frozen=True, slots=True)
class TableDefinition:
    """What the layout check needs of a definition.

    `columns` maps each declared column to its declared type. `key` is empty for a time
    series table, and `tenant_levels` is empty for a tenant-free one.
    """

    columns: dict[str, str]
    key: list[str]
    tenant_levels: list[str]

    @classmethod
    def parse(cls, text: str) -> TableDefinition:
        """Read a definition. Keys that layout version 1 does not name are ignored.

        Returns:
            The definition.

        Raises:
            DefinitionError: If the text is not a JSON object, one of the six keys is
                missing or malformed, or two of them contradict each other.
        """
        try:
            value = json.loads(text)
        except ValueError as error:
            msg = "is not JSON"
            raise DefinitionError(msg) from error
        _require(isinstance(value, dict), "is not a JSON object")
        for name in ("columns", "component", "key", "kind", "tenant_levels", "tenant_scope"):
            _require(name in value, f"has no {name!r}")
        _check_component(value["component"])
        columns = _columns(value["columns"])
        key = _names(value["key"], "key")
        _require(set(key) <= set(columns), "has a key column that is not a declared column")
        _require(value["kind"] in {"time_series", "keyed_state"}, "has an unknown 'kind'")
        _require(bool(key) == (value["kind"] == "keyed_state"), "has a key that its kind forbids")
        levels = _names(value["tenant_levels"], "tenant_levels")
        scope = value["tenant_scope"]
        _require(scope in {"tenant_scoped", "tenant_free"}, "has an unknown 'tenant_scope'")
        _require(
            bool(levels) == (scope == "tenant_scoped"),
            "has tenant levels that its scope forbids",
        )
        return cls(columns, key, levels)


def _require(holds: object, problem: str) -> None:
    if not holds:
        raise DefinitionError(problem)


def _check_component(value: object) -> None:
    if value is None:
        return
    _require(
        isinstance(value, dict)
        and isinstance(value.get("name"), str)
        and "version" in value
        and isinstance(value["version"], str | None),
        "has a malformed 'component'",
    )


def _columns(value: object) -> dict[str, str]:
    columns: dict[str, str] = {}
    malformed = "has malformed 'columns'"
    if not isinstance(value, list):
        raise DefinitionError(malformed)
    for column in value:
        if not isinstance(column, dict) or not isinstance(column.get("required"), bool):
            raise DefinitionError(malformed)
        name, declared = column.get("name"), column.get("type")
        if not isinstance(name, str) or not isinstance(declared, str):
            raise DefinitionError(malformed)
        _require(declared in COLUMN_TYPES, f"gives column {name!r} an unknown type {declared!r}")
        _require(name not in columns, f"declares column {name!r} twice")
        columns[name] = declared
    return columns


def _names(value: object, what: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        msg = f"has a malformed {what!r}"
        raise DefinitionError(msg)
    _require(len(set(value)) == len(value), f"names one of its {what!r} twice")
    return value
