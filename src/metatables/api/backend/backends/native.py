"""Existing PostgreSQL/SQLite implementations behind the shared backend contract."""
from metatables.api.backend.backends import contracts
from metatables.api.backend.backends.adapters import (
    postgresql_cascade_delete,
    postgresql_introspection,
    postgresql_table_delete,
    postgresql_tables,
    postgresql_time_index,
    postgresql_time_index_delete,
    postgresql_time_index_queries,
    postgresql_time_index_stats,
    postgresql_time_index_write,
)
from metatables.api.backend.backends.relation_tables import RelationTables


class NativeTables(RelationTables):
    def __init__(self, source):
        self.source = source

    def introspect(self, **command):
        return postgresql_introspection.introspect_postgresql_table(source=self.source, **command)

    def introspect_many(self, **command):
        return postgresql_introspection.introspect_postgresql_tables(source=self.source, **command)

    def create(self, **command):
        return postgresql_tables.create_physical_table(source=self.source, **command)

    def drop(self, **command):
        return postgresql_table_delete.drop_postgresql_table(source=self.source, **command)

    def drop_many(self, **command):
        return postgresql_cascade_delete.drop_postgresql_tables(source=self.source, **command)

    def tail(self, **command):
        command.pop("column_types", None)
        return postgresql_time_index.fetch_postgresql_time_index_tail(source=self.source, **command)

    def query(self, **command):
        command.pop("column_types", None)
        return postgresql_time_index_queries.fetch_postgresql_time_index_query(source=self.source, **command)

    def statistics(self, **command):
        return postgresql_time_index_stats.fetch_postgresql_index_statistics(source=self.source, **command)

    def rebuild_statistics(self, **command):
        return postgresql_time_index_stats.rebuild_postgresql_index_statistics(source=self.source, **command)

    def write_chunk(self, **command):
        command.pop("column_types", None)
        return postgresql_time_index_write.write_postgresql_time_index_chunk(source=self.source, **command)

    def delete_tail(self, **command):
        return postgresql_time_index_delete.delete_postgresql_time_index_tail(source=self.source, **command)

    def validate_registration(self, *, schema, contract, create):
        return None


class SQLiteTables(NativeTables):
    def validate_registration(self, *, schema, contract, create):
        from metatables.api.backend.backends.adapters.sqlite_connection import normalize_schema
        from metatables.api.backend.backends.adapters.sqlite_introspection import (
            validate_sqlite_contract,
        )
        from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
        normalize_schema(schema)
        validate_sqlite_contract(contract)
        if create:
            raise DataSourceAdmissionError('sqlite_requires_alembic',
                'SQLite managed tables require an Alembic provider.', status_code=409)


class PostgreSQLBackend:
    tables_type = NativeTables

    def __init__(self, source, descriptor):
        self.source, self.descriptor = source, descriptor
        self.tables = self.tables_type(source)
        self.catalog = descriptor.catalog
        from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess
        from metatables.api.backend.backends.restricted_sql import RestrictedSQL
        self.access = PostgreSQLAccess(self)
        self.sql = RestrictedSQL(self)

    def validate(self):
        from metatables.api.backend.backends.adapters.source_validation import validate_connection
        return validate_connection(self.source)

    def has_timescale(self, *, resolve_host=None):
        """Resolve the optional extension against this DataSource at invocation."""
        from metatables.api.backend.backends.adapters.postgresql_connection import (
            open_postgresql_connection,
        )
        with open_postgresql_connection(self.source, access="read", operation="timescale_status", resolve_host=resolve_host) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb')")
                return bool(cursor.fetchone()[0])


class SQLiteBackend(PostgreSQLBackend):
    tables_type = SQLiteTables

    def has_timescale(self, *, resolve_host=None):
        return False

    def __init__(self, source, descriptor):
        super().__init__(source, descriptor)
        from metatables.api.backend.backends.sqlite_access import SQLiteAccess
        self.access = SQLiteAccess(self)


class TimescaleBackend(PostgreSQLBackend):
    """PostgreSQL's core contract plus the existing optional Timescale operations."""
