"""Read-only verification of the selected database's required system schema."""

import logging
from time import monotonic

import sqlalchemy as sa

from metatables.api.backend.backends.contracts import CatalogConfigurationError
from metatables.api.backend.persistence.models import Base

logger = logging.getLogger("metatables.bootstrap")


class _SchemaInspection:
    """One validation's bulk reflection, retaining backend-specific checks.

    PostgreSQL reflects each kind of metadata for all required tables together.
    SQLAlchemy supplies per-table fallbacks for other dialects. Nothing is cached
    across validations, connections, or migrations.
    """

    def __init__(self, inspector, names):
        self.inspector = inspector
        self.bind = inspector.bind
        self.names = names
        self.reflected = {}

    def _get(self, kind, table, schema=None):
        key = (kind, schema)
        if key not in self.reflected:
            self.reflected[key] = getattr(self.inspector, f"get_multi_{kind}")(
                schema=schema, filter_names=self.names
            )
        return self.reflected[key][(schema, table)]

    def get_columns(self, table):
        return self._get("columns", table)

    def get_pk_constraint(self, table):
        return self._get("pk_constraint", table)

    def get_foreign_keys(self, table):
        return self._get("foreign_keys", table)

    def get_indexes(self, table, schema=None):
        return self._get("indexes", table, schema)

    def get_unique_constraints(self, table, schema=None):
        return self._get("unique_constraints", table, schema)

    def get_check_constraints(self, table):
        return self._get("check_constraints", table)


def validate_system_schema(connection, catalog):
    started = monotonic()
    inspector = sa.inspect(connection)
    names = set(inspector.get_table_names())
    tables = Base.metadata.sorted_tables
    if not {table.name for table in tables} <= names:
        raise CatalogConfigurationError("catalog_required_table_missing")
    inspector = _SchemaInspection(inspector, [table.name for table in tables])
    for table in tables:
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
    logger.info("System schema validated: %s tables in %.3fs", len(tables), monotonic() - started)
