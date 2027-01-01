"""Source-bound operations consumed by shared routes and application services."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from metatables.api.backend.backends.contracts import (
    PhysicalConnectionUnavailable,
    PhysicalIndexStatistics,
    PhysicalIndexStatisticsError,
    PhysicalIntrospectionError,
    PhysicalSnapshotPage,
    PhysicalTableDeleteError,
    PhysicalTableDeleteOutcomeUnknown,
    PhysicalTableError,
    PhysicalTableOutcomeUnknown,
    SQLExecutionError,
    TimeIndexConstraintError,
    TimeIndexDeleteError,
    TimeIndexDeleteOutcomeUnknown,
    TimeIndexDeleteSnapshot,
    TimeIndexQueryError,
    TimeIndexReadError,
    TimeIndexWriteError,
    TimeIndexWriteFailed,
    TimeIndexWriteOutcomeUnknown,
    TimeIndexWriteSnapshot,
)
from metatables.api.backend.backends.registry import backend_for
from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource


def caller_table_source(source, session, actor, *, write=False, table_uid=None, finalize=False):
    """Use a caller's database identity for server-generated table operations."""
    from dataclasses import replace
    backend = backend_for(source)
    # Statistics refresh reads physical data but writes the borrowed SQLite
    # catalog transaction. Acquire its native writer admission at the outset.
    identity = backend.access.admit_committed(session, actor, write=write or finalize)
    if table_uid is not None:
        from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
        from metatables.api.backend.persistence.grants import GrantRepository
        from metatables.api.backend.persistence.models import MetaTable
        if write or finalize:
            from sqlalchemy import select

            from metatables.api.backend.persistence.models import TimeIndexTable
            session.scalars(select(MetaTable).where(MetaTable.uid == table_uid)
                .with_for_update().with_hint(MetaTable, "WITH (XLOCK, ROWLOCK)", "mssql")
                .execution_options(populate_existing=True)).all()
            session.get(TimeIndexTable, table_uid, with_for_update=True, populate_existing=True)
        table = session.get(MetaTable, table_uid)
        if (table is None or table.data_source_uid != source.uid or table.provisioning_status != "active"
                or not GrantRepository(session).may_access_table(
                    table_uid=table_uid, actor=actor, action="tables.update_data" if write else "tables.get_data")):
            raise DataSourceAdmissionError("table_access_changed", "Table access changed.", status_code=404)
    return replace(source, execution_identity=identity)


def fetch_index_statistics(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: tuple[str, ...],
    max_coordinates: int = 10000,
    column_types: Mapping[str, str] | None = None,
):
    return backend_for(source).tables.statistics(
        physical_schema=physical_schema,
        physical_table_name=physical_table_name,
        time_index_name=time_index_name,
        identity_dimensions=identity_dimensions,
        max_coordinates=max_coordinates,
        column_types=column_types,
    )


def rebuild_index_statistics(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: tuple[str, ...],
    column_types: Mapping[str, str] | None = None,
):
    """A time-index table's statistics rebuilt from its rows, read as ``source``'s identity.

    ``column_types`` are the catalog's types, which spell each coordinate key as the
    client does whatever the engine stores (MetaTables #140).
    """
    return backend_for(source).tables.rebuild_statistics(
        physical_schema=physical_schema,
        physical_table_name=physical_table_name,
        time_index_name=time_index_name,
        identity_dimensions=identity_dimensions,
        column_types=column_types,
    )


def fetch_time_index_tail(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: Sequence[str],
    allowed_columns: Sequence[str],
    dimension_filters: Mapping[str, Sequence[object]] | None,
    columns: Sequence[str] | None,
    limit: int,
    offset: int,
    ascending: bool = False,
    column_types: Mapping[str, str] | None = None,
):
    return backend_for(source).tables.tail(
        physical_schema=physical_schema,
        physical_table_name=physical_table_name,
        time_index_name=time_index_name,
        identity_dimensions=identity_dimensions,
        allowed_columns=allowed_columns,
        dimension_filters=dimension_filters,
        columns=columns,
        limit=limit,
        offset=offset,
        ascending=ascending,
        column_types=column_types,
    )


def drop_tables(*, source, tables):
    return backend_for(source).tables.drop_many(tables=tables)


def create_physical_table(
    *,
    source: RuntimeDataSource,
    schema_name: str | None,
    table_name: str,
    contract: Mapping[str, Any],
    management_mode: str = "platform_managed",
    foreign_key_targets: Mapping[str, tuple[str, str]] | None = None,
    if_not_exists: bool = True,
):
    return backend_for(source).tables.create(
        schema_name=schema_name,
        table_name=table_name,
        contract=contract,
        management_mode=management_mode,
        foreign_key_targets=foreign_key_targets,
        if_not_exists=if_not_exists,
    )


def write_time_index_chunk(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: Sequence[str],
    allowed_columns: Sequence[str],
    records: Sequence[Mapping[str, object]],
    overwrite: bool,
    column_types: Mapping[str, str] | None = None,
):
    return backend_for(source).tables.write_chunk(
        physical_schema=physical_schema,
        physical_table_name=physical_table_name,
        time_index_name=time_index_name,
        identity_dimensions=identity_dimensions,
        allowed_columns=allowed_columns,
        records=records,
        overwrite=overwrite,
        column_types=column_types,
    )


def execute_sql(
    *,
    source,
    identity,
    sql_text,
    operation="select",
    parameters=None,
    parameter_types=None,
    result_types=None,
    max_rows=1000,
    offset=0,
    statement_timeout_ms=15000,
    raw_query=False,
):
    return backend_for(source).sql.execute(
        identity=identity,
        sql_text=sql_text,
        operation=operation,
        parameters=parameters,
        parameter_types=parameter_types,
        result_types=result_types,
        max_rows=max_rows,
        offset=offset,
        statement_timeout_ms=statement_timeout_ms,
        raw_query=raw_query,
    )


def execute_sql_transaction(
    *,
    source,
    identity,
    statements,
    operation,
    max_rows=1000,
    offset=0,
    statement_timeout_ms=15000,
):
    return backend_for(source).sql.execute_transaction(
        identity=identity,
        statements=statements,
        operation=operation,
        max_rows=max_rows,
        offset=offset,
        statement_timeout_ms=statement_timeout_ms,
    )


def fetch_time_index_query(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: Sequence[str],
    allowed_columns: Sequence[str],
    start_date: object | None = None,
    end_date: object | None = None,
    great_or_equal: bool = True,
    less_or_equal: bool = True,
    dimension_filters: Mapping[str, Sequence[object]] | None = None,
    index_coordinates: Sequence[Mapping[str, object]] | None = None,
    dimension_range_map: Sequence[Mapping[str, object]] | None = None,
    columns: Sequence[str] | None = None,
    limit: int = 500,
    offset: int = 0,
    latest: bool = False,
    column_types: Mapping[str, str] | None = None,
):
    return backend_for(source).tables.query(
        physical_schema=physical_schema,
        physical_table_name=physical_table_name,
        time_index_name=time_index_name,
        identity_dimensions=identity_dimensions,
        allowed_columns=allowed_columns,
        start_date=start_date,
        end_date=end_date,
        great_or_equal=great_or_equal,
        less_or_equal=less_or_equal,
        dimension_filters=dimension_filters,
        index_coordinates=index_coordinates,
        dimension_range_map=dimension_range_map,
        columns=columns,
        limit=limit,
        offset=offset,
        latest=latest,
        column_types=column_types,
    )


def introspect_physical_table(
    *, source: RuntimeDataSource, physical_schema: str | None, physical_table_name: str
):
    return backend_for(source).tables.introspect(
        physical_schema=physical_schema, physical_table_name=physical_table_name
    )


def introspect_physical_tables(*, source: RuntimeDataSource, physical_tables):
    """Inspect an authorized batch, retaining independent per-table failures."""
    tables = backend_for(source).tables
    requested = list(dict.fromkeys(physical_tables))
    if not requested:
        return {}
    try:
        return tables.introspect_many(physical_tables=requested)
    except PhysicalIntrospectionError:
        # A bulk SQL failure must not prevent unaffected tables from finalizing.
        # Each retry owns a fresh transaction after the batch was rolled back.
        results = {}
        for schema, name in requested:
            try:
                results[(schema, name)] = tables.introspect(
                    physical_schema=schema, physical_table_name=name
                )
            except PhysicalIntrospectionError as exc:
                results[(schema, name)] = exc
        return results


def provider_physical_storage(*, source: RuntimeDataSource, table_names: Sequence[str]):
    """Where a migration provider's tables exist and who owns them (MetaTables #50).

    Only PostgreSQL and TimescaleDB keep the catalog in a schema that unqualified
    application DDL can reach; other engines report nothing.
    """
    if source.class_type not in {"postgresql", "timescale_db"} or not table_names:
        return []
    from metatables.api.backend.backends.adapters.postgresql_introspection import (
        postgresql_provider_storage,
    )

    return postgresql_provider_storage(source=source, table_names=list(table_names))


def drop_table(*, source: RuntimeDataSource, physical_schema: str | None, physical_table_name: str):
    return backend_for(source).tables.drop(
        physical_schema=physical_schema, physical_table_name=physical_table_name
    )


def delete_time_index_tail(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: Sequence[str],
    after_date: object | None,
    dimension_filters: Mapping[str, Sequence[object]] | None,
    index_coordinates: Sequence[Mapping[str, object]] | None,
    dimension_range_map: Sequence[Mapping[str, object]] | None,
    column_types: Mapping[str, str] | None = None,
):
    return backend_for(source).tables.delete_tail(
        physical_schema=physical_schema,
        physical_table_name=physical_table_name,
        time_index_name=time_index_name,
        identity_dimensions=identity_dimensions,
        after_date=after_date,
        dimension_filters=dimension_filters,
        index_coordinates=index_coordinates,
        dimension_range_map=dimension_range_map,
        column_types=column_types,
    )
