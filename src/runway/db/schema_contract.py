from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, inspect, text

SCHEMA_CONTRACT_VERSION = "runway-schema-contract-v1"


def _string_list(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value]


def _normalized_sql_text(value: object) -> str | None:
    if value is None:
        return None
    sql = str(value)
    parts: list[str] = []
    pending_space = False
    quote: str | None = None
    bracket_quote = False
    position = 0
    while position < len(sql):
        char = sql[position]
        next_char = sql[position + 1] if position + 1 < len(sql) else ""
        if bracket_quote:
            parts.append(char)
            if char == "]":
                bracket_quote = False
            position += 1
            continue
        if quote is not None:
            parts.append(char)
            if char == quote:
                if next_char == quote and quote in {"'", '"', "`"}:
                    parts.append(next_char)
                    position += 2
                    continue
                quote = None
            position += 1
            continue
        if char.isspace():
            pending_space = bool(parts)
            position += 1
            continue
        if char == "-" and next_char == "-":
            newline = sql.find("\n", position + 2)
            position = len(sql) if newline == -1 else newline + 1
            pending_space = bool(parts)
            continue
        if char == "/" and next_char == "*":
            end = sql.find("*/", position + 2)
            position = len(sql) if end == -1 else end + 2
            pending_space = bool(parts)
            continue
        if pending_space:
            parts.append(" ")
            pending_space = False
        if char in {"'", '"', "`"}:
            quote = char
        elif char == "[":
            bracket_quote = True
        parts.append(char)
        position += 1
    return "".join(parts)


def _index_where_clause(index: object, raw_where: str | None = None) -> str | None:
    if not isinstance(index, dict):
        return None
    where = raw_where
    if where is None:
        options = index.get("dialect_options")
        if not isinstance(options, dict):
            return None
        where = options.get("sqlite_where")
        if where is None and isinstance(options.get("sqlite"), dict):
            where = options["sqlite"].get("where")
    return _normalized_sql_text(where)


def _skip_sql_trivia(sql: str, position: int) -> int:
    while position < len(sql):
        if sql[position].isspace():
            position += 1
        elif sql.startswith("--", position):
            newline = sql.find("\n", position + 2)
            position = len(sql) if newline == -1 else newline + 1
        elif sql.startswith("/*", position):
            end = sql.find("*/", position + 2)
            position = len(sql) if end == -1 else end + 2
        else:
            break
    return position


def _sqlite_index_predicate(index_sql: object) -> str | None:
    if not isinstance(index_sql, str):
        return None
    depth = 0
    quote: str | None = None
    bracket_quote = False
    line_comment = False
    block_comment = False
    position = 0
    column_list_end: int | None = None
    while position < len(index_sql):
        char = index_sql[position]
        next_char = index_sql[position + 1] if position + 1 < len(index_sql) else ""
        if line_comment:
            if char == "\n":
                line_comment = False
        elif block_comment:
            if char == "*" and next_char == "/":
                block_comment = False
                position += 1
        elif bracket_quote:
            if char == "]":
                bracket_quote = False
        elif quote is not None:
            if char == quote:
                if next_char == quote and quote in {"'", '"', "`"}:
                    position += 1
                else:
                    quote = None
        elif char == "-" and next_char == "-":
            line_comment = True
            position += 1
        elif char == "/" and next_char == "*":
            block_comment = True
            position += 1
        elif char in {"'", '"', "`"}:
            quote = char
        elif char == "[":
            bracket_quote = True
        elif char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
            if depth == 0:
                column_list_end = position
                break
        position += 1
    if column_list_end is None:
        return None

    where_start = _skip_sql_trivia(index_sql, column_list_end + 1)
    keyword = index_sql[where_start : where_start + 5].lower()
    after_keyword = index_sql[where_start + 5] if where_start + 5 < len(index_sql) else ""
    if keyword != "where" or after_keyword.isalnum() or after_keyword == "_":
        return None
    predicate = index_sql[where_start + 5 :]
    return predicate if predicate.strip() else None


def _sqlite_partial_index_predicates(connection: Connection) -> dict[str, str]:
    if connection.dialect.name != "sqlite":
        return {}
    rows = connection.exec_driver_sql(
        "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
    ).all()
    predicates: dict[str, str] = {}
    for name, index_sql in rows:
        predicate = _sqlite_index_predicate(index_sql)
        if predicate is not None:
            predicates[str(name)] = predicate
    return predicates


def _normalized_default(value: object) -> str | None:
    if value is None:
        return None
    return " ".join(str(value).split())


def normalized_schema(engine: Engine) -> dict[str, object]:
    """Return a deterministic structural contract for the current database."""
    tables: dict[str, object] = {}
    with engine.connect() as connection:
        inspector = inspect(connection)
        sqlite_predicates = _sqlite_partial_index_predicates(connection)
        for table in sorted(inspector.get_table_names()):
            columns = sorted(
                (
                    {
                        "name": str(column["name"]),
                        "type": str(column["type"]).upper(),
                        "nullable": bool(column.get("nullable", True)),
                        "default": _normalized_default(column.get("default")),
                        "primary_key": int(str(column.get("primary_key", 0) or 0)),
                    }
                    for column in inspector.get_columns(table)
                ),
                key=lambda row: str(row["name"]),
            )
            foreign_keys = sorted(
                (
                    {
                        "columns": _string_list(foreign_key.get("constrained_columns")),
                        "referred_table": str(foreign_key.get("referred_table") or ""),
                        "referred_columns": _string_list(foreign_key.get("referred_columns")),
                        "ondelete": (
                            str(options["ondelete"])
                            if isinstance(
                                options := foreign_key.get("options"),
                                dict,
                            )
                            and options.get("ondelete") is not None
                            else None
                        ),
                    }
                    for foreign_key in inspector.get_foreign_keys(table)
                ),
                key=lambda row: (
                    row["columns"],
                    row["referred_table"],
                    row["referred_columns"],
                ),
            )
            indexes = sorted(
                (
                    {
                        "name": str(index.get("name") or ""),
                        "columns": _string_list(index.get("column_names")),
                        "unique": bool(index.get("unique", False)),
                        "where": _index_where_clause(
                            index,
                            sqlite_predicates.get(str(index.get("name") or "")),
                        ),
                    }
                    for index in inspector.get_indexes(table)
                ),
                key=lambda row: (row["name"], row["columns"]),
            )
            unique_constraints = sorted(
                (
                    {
                        "name": str(constraint.get("name") or ""),
                        "columns": _string_list(constraint.get("column_names")),
                    }
                    for constraint in inspector.get_unique_constraints(table)
                ),
                key=lambda row: (row["name"], row["columns"]),
            )
            check_constraints = sorted(
                (
                    {
                        "name": str(constraint.get("name") or ""),
                        "sqltext": " ".join(str(constraint.get("sqltext") or "").split()),
                    }
                    for constraint in inspector.get_check_constraints(table)
                ),
                key=lambda row: (row["name"], row["sqltext"]),
            )
            tables[table] = {
                "columns": columns,
                "foreign_keys": foreign_keys,
                "indexes": indexes,
                "unique_constraints": unique_constraints,
                "check_constraints": check_constraints,
            }
    return {
        "contract_version": SCHEMA_CONTRACT_VERSION,
        "tables": tables,
    }


def schema_fingerprint(contract: dict[str, object]) -> str:
    encoded = json.dumps(
        contract,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def current_migration(engine: Engine) -> str | None:
    with engine.connect() as connection:
        row = connection.execute(text("SELECT version_num FROM alembic_version")).first()
    return str(row[0]) if row else None


def schema_snapshot(engine: Engine) -> dict[str, object]:
    contract = normalized_schema(engine)
    tables = contract["tables"]
    if not isinstance(tables, dict):
        raise RuntimeError("normalized schema contract has no table mapping")
    return {
        "contract_version": SCHEMA_CONTRACT_VERSION,
        "migration": current_migration(engine),
        "fingerprint": schema_fingerprint(contract),
        "table_count": len(tables),
        "contract": contract,
    }


def write_schema_snapshot(engine: Engine, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(schema_snapshot(engine), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return destination


def load_schema_snapshot(path: Path) -> dict[str, Any]:
    payload: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path} does not contain a schema snapshot object")
    return payload


def compare_schema_snapshots(
    expected: dict[str, object],
    observed: dict[str, object],
) -> dict[str, object]:
    expected_fingerprint = str(expected.get("fingerprint") or "")
    observed_fingerprint = str(observed.get("fingerprint") or "")
    differences = _schema_differences(expected, observed)
    return {
        "matches": (
            expected_fingerprint == observed_fingerprint
            and not differences["missing_tables"]
            and not differences["unexpected_tables"]
            and not differences["tables"]
        ),
        "expected_migration": expected.get("migration"),
        "observed_migration": observed.get("migration"),
        "expected_fingerprint": expected_fingerprint,
        "observed_fingerprint": observed_fingerprint,
        "differences": differences,
    }


def _schema_differences(
    expected: dict[str, object],
    observed: dict[str, object],
) -> dict[str, object]:
    expected_tables = _snapshot_tables(expected)
    observed_tables = _snapshot_tables(observed)
    shared_tables = sorted(expected_tables.keys() & observed_tables.keys())
    table_differences: dict[str, object] = {}
    for table in shared_tables:
        expected_table = expected_tables[table]
        observed_table = observed_tables[table]
        differences: dict[str, object] = {}
        for collection, identity_fields in (
            ("columns", ("name",)),
            ("indexes", ("name", "columns")),
            (
                "foreign_keys",
                ("columns", "referred_table", "referred_columns", "ondelete"),
            ),
            ("unique_constraints", ("name", "columns")),
            ("check_constraints", ("name", "sqltext")),
        ):
            expected_rows = _contract_rows(expected_table, collection)
            observed_rows = _contract_rows(observed_table, collection)
            expected_by_identity = {
                _row_identity(row, identity_fields): row for row in expected_rows
            }
            observed_by_identity = {
                _row_identity(row, identity_fields): row for row in observed_rows
            }
            missing = [
                expected_by_identity[key]
                for key in sorted(expected_by_identity.keys() - observed_by_identity.keys())
            ]
            unexpected = [
                observed_by_identity[key]
                for key in sorted(observed_by_identity.keys() - expected_by_identity.keys())
            ]
            changed = [
                {
                    "expected": expected_by_identity[key],
                    "observed": observed_by_identity[key],
                }
                for key in sorted(expected_by_identity.keys() & observed_by_identity.keys())
                if expected_by_identity[key] != observed_by_identity[key]
            ]
            if missing:
                differences[f"missing_{collection}"] = missing
            if unexpected:
                differences[f"unexpected_{collection}"] = unexpected
            if changed:
                differences[f"changed_{collection}"] = changed
        if differences:
            table_differences[table] = differences
    return {
        "missing_tables": sorted(expected_tables.keys() - observed_tables.keys()),
        "unexpected_tables": sorted(observed_tables.keys() - expected_tables.keys()),
        "tables": table_differences,
    }


def _snapshot_tables(snapshot: dict[str, object]) -> dict[str, dict[str, object]]:
    contract = snapshot.get("contract")
    if not isinstance(contract, dict):
        return {}
    tables = contract.get("tables")
    if not isinstance(tables, dict):
        return {}
    return {str(name): value for name, value in tables.items() if isinstance(value, dict)}


def _contract_rows(
    table: dict[str, object],
    collection: str,
) -> list[dict[str, object]]:
    value = table.get(collection)
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _row_identity(
    row: dict[str, object],
    fields: tuple[str, ...],
) -> str:
    return json.dumps(
        [row.get(field) for field in fields],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
