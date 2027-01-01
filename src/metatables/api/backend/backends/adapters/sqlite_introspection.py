"""SQLite catalog facts projected into the common physical snapshot contract."""

from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

from metatables.api.backend.backends.adapters.sqlite_connection import normalize_schema
from metatables.api.backend.backends.batch_inspection import BatchInspector
from metatables.api.backend.backends.contracts import PhysicalIntrospectionError
from metatables.api.backend.domain.data_source_rules import require_data_source_access


def introspect_sqlite_table(*, source, physical_schema, physical_table_name):
    result = introspect_sqlite_tables(
        source=source, physical_tables=[(physical_schema, physical_table_name)]
    )[(physical_schema, physical_table_name)]
    if isinstance(result, PhysicalIntrospectionError):
        raise result
    return result


def introspect_sqlite_tables(*, source, physical_tables):
    for schema, _ in physical_tables:
        normalize_schema(schema)
    require_data_source_access(source, access="read")
    # mode=ro prevents an introspection request from creating a missing store.
    url = URL.create("sqlite", database=str(source.connection.path))
    import sqlite3

    engine = create_engine(
        url, creator=lambda: sqlite3.connect(source.connection.path.as_uri() + "?mode=ro", uri=True)
    )
    try:
        with engine.connect() as connection:
            inspector = BatchInspector(inspect(connection), [(None, name) for _, name in physical_tables])
            results = {}
            for schema, name in physical_tables:
                if not inspector.has_table(name):
                    results[(schema, name)] = PhysicalIntrospectionError("physical_table_not_found")
                else:
                    results[(schema, name)] = _snapshot(inspector, name)
            return results
    except (SQLAlchemyError, sqlite3.Error) as exc:
        raise PhysicalIntrospectionError("physical_table_introspection_failed") from exc
    finally:
        engine.dispose()


def _snapshot(inspector, physical_table_name):
    primary = inspector.get_pk_constraint(physical_table_name)
    pk_columns = primary.get("constrained_columns", [])
    columns = []
    for ordinal, item in enumerate(inspector.get_columns(physical_table_name), 1):
        backend = str(item["type"])
        logical = {
            "DATETIME": "datetime",
            "TIMESTAMP": "datetime",
            "BOOLEAN": "bool",
            "FLOAT": "float64",
            "REAL": "float64",
            "INTEGER": "int64",
            "JSON": "json",
            "DATE": "date",
            "NUMERIC": "numeric",
            "DECIMAL": "numeric",
        }.get(backend.split("(", 1)[0].strip(), "string")
        columns.append(
            {
                "name": item["name"],
                "data_type": logical,
                "backend_type": backend,
                "nullable": item["nullable"] and item["name"] not in pk_columns,
                "ordinal_position": ordinal,
            }
        )
    indexes = [
        {
            "name": item["name"],
            "columns": item["column_names"],
            "unique": bool(item["unique"]),
            "method": None,
            "expression": None,
        }
        for item in inspector.get_indexes(physical_table_name)
    ]
    constraints = []
    if pk_columns:
        constraints.append(
            {
                "name": primary.get("name"),
                "constraint_type": "p",
                "source_columns": pk_columns,
            }
        )
    for item in inspector.get_unique_constraints(physical_table_name):
        constraints.append(
            {
                "name": item["name"],
                "constraint_type": "u",
                "source_columns": item["column_names"],
            }
        )
        indexes.append(
            {
                "name": item["name"]
                or f"uq_{physical_table_name}_{'_'.join(item['column_names'])}",
                "columns": item["column_names"],
                "unique": True,
                "method": None,
                "expression": None,
            }
        )
    for item in inspector.get_foreign_keys(physical_table_name):
        constraints.append(
            {
                "name": item["name"],
                "constraint_type": "f",
                "source_columns": item["constrained_columns"],
                "target_schema_name": "public",
                "target_table_name": item["referred_table"],
                "target_columns": item["referred_columns"],
                "on_delete": item.get("options", {}).get("ondelete", "restrict").lower(),
            }
        )
    return {
        "dialect": "sqlite",
        "schema_name": "public",
        "table_name": physical_table_name,
        "columns": columns,
        "indexes": indexes,
        "constraints": constraints,
    }


def validate_sqlite_contract(contract):
    """Reject unsupported DDL before reserving catalog state or opening a store.

    A managed table's schema is its namespace, which SQLite keeps in the name (ADR 0042).
    """
    from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError

    table = (contract.get("physical") or {}).get("table_name") or "the table"
    # JSONB is stored as JSON and NUMERIC as SQLite numbers (about 15 significant
    # digits, the precision the client's float64 frames already carry).
    for column in contract.get("columns", []):
        kind = str(column.get("data_type", "")).lower()
        backend = str(column.get("backend_type") or "").lower()
        if kind == "uint64" or "[]" in backend:
            raise DataSourceAdmissionError(
                "unsupported_sqlite_type",
                f"Column {column.get('name')!r} of {table} is {column.get('backend_type') or kind}; "
                "SQLite has no unsigned 64-bit integer or array type.",
                status_code=409,
                field=f"table_contract.columns.{column.get('name')}",
            )
    for index in contract.get("indexes", []):
        if index.get("method") not in (None, "", "btree") or index.get("expression"):
            raise DataSourceAdmissionError(
                "unsupported_sqlite_index",
                f"Index {index.get('name')!r} of {table} is not a column index; SQLite supports column indexes only.",
                status_code=409,
                field=f"table_contract.indexes.{index.get('name')}",
            )
