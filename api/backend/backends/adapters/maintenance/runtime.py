"""Bind database helpers to current, capability-checked material.

This is an internal execution boundary. The HTTP/application layer remains
responsible for the requesting actor and every declared catalog object grant.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from functools import wraps
from inspect import signature
from typing import Any
from urllib.parse import quote, urlencode

import psycopg2
from sqlalchemy import URL

from api.backend.backends.adapters.postgresql_connection import (
    PhysicalConnectionUnavailable,
    _tls_file,
    open_postgresql_connection,
)
from api.backend.domain.data_source_rules import DataSourceAccess
from api.backend.integrations.runtime_data_sources import RuntimeDataSource

from . import postgresql, timescaledb


class DatabaseOperationError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


# Legacy functions remain available locally; this registry admits the bound
# convenience API without allowing a caller to override credential material.
_READ_FUNCTIONS = {
    "execute_query", "execute_query_as_df", "get_database_usage_stats",
    "get_database_total_size_gib", "get_postgresql_database_status",
    "fetch_time_scale_data", "fetch_time_scale_tail_data", "fetch_time_scale_raw_query",
    "fetch_time_scale_data_multi", "fetch_postgresql_time_indexed_data",
    "fetch_postgresql_raw_query", "fetch_postgresql_time_indexed_data_multi",
    "get_last_row_type1", "get_last_rows_type2", "get_last_rows_by_index_dimensions",
}
_WRITE_FUNCTIONS = {
    "direct_table_update", "bulk_update_time_indexed_table",
    "ensure_database_usage_snapshot_table", "insert_database_usage_snapshot",
    "snapshot_postgresql_database_usage",
}
_TIMESCALE_FUNCTIONS = {
    "add_compression_policy": ("write", "supports_compression_policy"),
    "add_retention_policy": ("write", "supports_retention_policy"),
    "get_compression_details": ("read", "supports_compression_policy"),
    "get_compression_delta": ("read", "supports_compression_policy"),
    "decompress_table_in_range": ("write", "supports_compression_policy"),
    "get_next_scheduled_compression_job": ("read", "supports_compression_policy"),
    "get_timescaledb_extension_status": ("read", "supports_timescale_extension"),
    "get_timescaledb_database_status": ("read", "supports_timescale_extension"),
    "convert_usage_snapshot_table_to_hypertable": ("write", "supports_hypertables"),
    "snapshot_database_usage": ("write", "supports_hypertables"),
}
_METHODS = {
    "get_database_status": ("read", "supports_table_introspection"),
    "get_all_table_names": ("read", "supports_table_introspection"),
    "delete_table": ("write", "supports_table_ddl"),
    "truncate_tables_data": ("write", "supports_table_ddl"),
    "create_multi_index_table_for_metadata": ("write", "supports_table_ddl"),
    "insert_into_multi_index_table": ("write", "supports_dynamic_tables"),
    "get_last_observation_by_index_dimensions": ("read", "supports_time_indexed_fetch"),
    "get_metadata_table_latest_value": ("read", "supports_time_indexed_fetch"),
    "get_and_set_table_latest_value_by_indices": ("read", "supports_time_indexed_fetch"),
    "delete_after_date": ("write", "supports_dynamic_tables"),
    "hyper_exist": ("read", "supports_hypertables"),
    "get_retention_details": ("read", "supports_retention_policy"),
    "verify_policies": ("read", "supports_timescale_extension"),
}


class _BoundOperations:
    def __init__(self, source, uri, access, resolve_host):
        self._source = source
        self._uri = uri
        self._access = access
        self._resolve_host = resolve_host
        self._active = True
        self.default_schema = source.connection.default_schema
        for capability in source.capabilities.enabled_capabilities:
            setattr(self, capability, True)

    def __repr__(self):
        return f"<{type(self).__name__} source_uid={self._source.uid}>"

    def _check_active(self):
        if not self._active:
            raise DatabaseOperationError("database_operation_context_closed")

    def _admit(self, operation, access, capability):
        self._check_active()
        if access == "write" and self._access != "write":
            raise DatabaseOperationError("database_operation_readonly_context")
        self._source.capabilities.require_operation(
            operation=operation, access=access, capability=capability
        )

    def __getattribute__(self, name):
        method = super().__getattribute__(name)
        if name in _METHODS:
            @wraps(method)
            def checked(*args, **kwargs):
                self._admit(name, *_METHODS[name])
                return method(*args, **kwargs)
            return checked
        return method

    @property
    def connection_uri(self):
        self._check_active()
        return self._uri

    def get_concrete_instance(self):
        self._check_active()
        return self

    @contextmanager
    def get_connection(self):
        self._check_active()
        with open_postgresql_connection(
            self._source, access=self._access, operation="database_operations",
            resolve_host=self._resolve_host,
        ) as connection:
            connection.set_session(readonly=self._access == "read")
            yield connection

    def execute_query(self, query):
        self._admit("execute_query", self._access,
                    "supports_readonly_sql" if self._access == "read" else "supports_dynamic_tables")
        with self.get_connection() as connection, connection.cursor() as cursor:
            cursor.execute(query)
            rows = cursor.fetchall() if cursor.description else None
            connection.commit()
            return rows

    def call(self, name: str, **kwargs: Any):
        """Call an inventoried function with this DataSource's connection only."""
        if name in _TIMESCALE_FUNCTIONS:
            if self._source.class_type != "timescale_db":
                raise DatabaseOperationError("timescaledb_data_source_required")
            self._admit(name, *_TIMESCALE_FUNCTIONS[name])
            self._source.capabilities.require_capability("supports_timescale_extension")
            function = getattr(timescaledb, name)
        elif name in _WRITE_FUNCTIONS:
            self._admit(name, "write", "supports_dynamic_tables")
            function = getattr(postgresql, name)
        elif name in _READ_FUNCTIONS:
            capability = "supports_readonly_sql" if name in {
                "execute_query", "execute_query_as_df", "fetch_time_scale_raw_query",
                "fetch_postgresql_raw_query",
            } else "supports_time_indexed_fetch" if name.startswith(("fetch_", "get_last_")) else "supports_table_introspection"
            self._admit(name, "read", capability)
            function = getattr(postgresql, name)
        else:
            raise DatabaseOperationError("unknown_database_operation")
        parameters = signature(function).parameters
        if any(key in kwargs for key in (
            "connection_uri", "time_series_orm_db_connection", "connect_fn"
        )):
            raise DatabaseOperationError("database_connection_override_forbidden")
        connection_parameter = (
            "time_series_orm_db_connection" if "time_series_orm_db_connection" in parameters
            else "connection_uri"
        )
        kwargs[connection_parameter] = self.connection_uri
        if "schema_name" in parameters:
            kwargs.setdefault("schema_name", self.default_schema)
        return function(**kwargs)


class PostgreSQLRuntimeOperations(_BoundOperations, postgresql.PostgreSQLOperations):
    pass


class TimescaleRuntimeOperations(_BoundOperations, timescaledb.TimeScaleDBOperations):
    pass


@contextmanager
def database_operations(
    source: RuntimeDataSource, *, access: DataSourceAccess,
    resolve_host: Callable[[str], str] | None = None,
) -> Iterator[PostgreSQLRuntimeOperations | TimescaleRuntimeOperations]:
    """Own URI/TLS lifetime and admit each internal operation locally.

    Read contexts default every helper-created connection to a read-only
    transaction. This is a database execution adapter, not a SQL/object sandbox.
    """
    source.capabilities.require_operation(
        operation="database_operations", access=access,
        capability="supports_postgresql_connection",
    )
    if source.status != "AVAILABLE" or source.class_type not in {"postgresql", "timescale_db"}:
        raise PhysicalConnectionUnavailable()
    settings = source.connection
    host = resolve_host(settings.host) if resolve_host else settings.host
    if not isinstance(host, str) or not host:
        raise PhysicalConnectionUnavailable()
    with ExitStack() as stack:
        query = {"sslmode": settings.ssl_mode}
        for name, material in (
            ("sslrootcert", settings.tls_ca_certificate),
            ("sslcert", settings.tls_client_certificate),
            ("sslkey", settings.tls_client_key),
        ):
            path = _tls_file(stack, material)
            if path:
                query[name] = path
        if access == "read":
            query["options"] = "-c default_transaction_read_only=on"
        uri = URL.create(
            "postgresql", username=settings.database_user, password=settings.password,
            host=host, port=settings.port, database=settings.database_name,
        ).render_as_string(hide_password=False) + "?" + urlencode(query, quote_via=quote)
        cls = TimescaleRuntimeOperations if source.class_type == "timescale_db" else PostgreSQLRuntimeOperations
        bound = cls(source, uri, access, resolve_host)
        try:
            yield bound
        except psycopg2.Error:
            raise DatabaseOperationError("database_operation_failed") from None
        finally:
            bound._active = False
            bound._uri = None
