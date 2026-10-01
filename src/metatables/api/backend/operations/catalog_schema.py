"""Read-only verification of the selected database's required system schema."""

import re

import sqlalchemy as sa

from metatables.api.backend.backends.contracts import CatalogConfigurationError
from metatables.api.backend.persistence.models import Base


def validate_system_schema(connection, catalog):
    inspector = sa.inspect(connection)
    names = set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in names:
            raise CatalogConfigurationError("catalog_required_table_missing")
        columns = {c["name"]: c for c in inspector.get_columns(table.name)}
        for expected in table.columns:
            actual = columns.get(expected.name)
            if actual is None or actual["nullable"] != expected.nullable:
                raise CatalogConfigurationError("catalog_column_definition_drift")
            if not catalog.column_type_matches(expected.type, actual["type"], connection.dialect):
                raise CatalogConfigurationError(
                    f"catalog_column_type_drift: {table.name}.{expected.name} expected {expected.type.compile(dialect=connection.dialect)}, found {actual['type'].compile(dialect=connection.dialect)}"
                )
        pk = inspector.get_pk_constraint(table.name).get("constrained_columns") or []
        if pk != [c.name for c in table.primary_key.columns]:
            raise CatalogConfigurationError("catalog_primary_key_drift")
        checks = {item["name"] for item in catalog.check_constraints(inspector, table.name)}
        if not {c.name for c in table.constraints if isinstance(c, sa.CheckConstraint)} <= checks:
            raise CatalogConfigurationError("catalog_check_constraint_missing")
        indexes = catalog.index_names(inspector, table.name)
        required = {i.name for i in table.indexes} | {
            c.name for c in table.constraints if isinstance(c, sa.UniqueConstraint)
        }
        if not required <= indexes:
            raise CatalogConfigurationError("catalog_unique_constraint_or_index_missing")
        definitions = catalog.index_definitions(inspector, table.name)
        for expected in list(table.indexes) + [
            c for c in table.constraints if isinstance(c, sa.UniqueConstraint)
        ]:
            catalog.validate_index(expected, definitions[expected.name])
        actual_fk = {
            (tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]))
            for fk in inspector.get_foreign_keys(table.name)
        }
        expected_fk = {
            (
                tuple(e.parent.name for e in fk.elements),
                fk.referred_table.name,
                tuple(e.column.name for e in fk.elements),
            )
            for fk in table.foreign_key_constraints
        }
        if not expected_fk <= actual_fk:
            raise CatalogConfigurationError("catalog_foreign_key_missing")
