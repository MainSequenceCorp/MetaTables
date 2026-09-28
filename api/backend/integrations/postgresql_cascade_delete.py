from api.backend.integrations.sqlite_connection import configure_cursor, drop_relations

"""Drop an explicitly authorized set of relations in one PostgreSQL transaction."""
from psycopg2 import sql

from api.backend.integrations.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from api.backend.integrations.postgresql_table_delete import (
    PhysicalTableDeleteError,
    PhysicalTableDeleteOutcomeUnknown,
)


def drop_postgresql_tables(*, source, tables):
    source.capabilities.require_operation(operation='cascade_delete_tables', access='write', capability='supports_table_ddl')
    if not tables:
        return
    identities = []
    for schema, name in tables:
        schema = schema or source.connection.default_schema
        if not schema or not name or '\x00' in schema or '\x00' in name:
            raise PhysicalTableDeleteError('invalid_physical_identity')
        identities.append(sql.Identifier(schema, name))
    with open_postgresql_connection(source, access='write', operation='cascade_delete_tables') as conn:
        try:
            with conn.cursor() as cursor:
                configure_cursor(cursor, readonly=False, statement_timeout_ms=45000)
                # All registered dependencies were authorized as a complete plan.
                # Physical CASCADE can also remove unregistered database dependents.
                drop_relations(cursor, identities, cascade=True)
        except DATABASE_ERRORS:
            conn.rollback()
            raise PhysicalTableDeleteError('physical_table_delete_failed') from None
        try:
            conn.commit()
        except DATABASE_ERRORS:
            raise PhysicalTableDeleteOutcomeUnknown() from None
