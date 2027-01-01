"""SQLAlchemy physical operations shared by MySQL and MSSQL backends.

These methods receive catalog-admitted identities. They never mutate catalog
records or decide grants, registration ownership, or journal transitions.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from metatables.api.backend.backends.batch_inspection import BatchInspector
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
from metatables.api.backend.backends.restricted_sql import RestrictedSQL
from metatables.api.backend.domain.data_source_rules import require_data_source_access
from metatables.api.backend.domain.index_statistics import coordinate_key

logger = logging.getLogger(__name__)


@contextmanager
def write_step(step):
    """Say which step of a chunk write a database error stopped (#201)."""
    try:
        yield
    except SQLAlchemyError as exc:
        raise TimeIndexWriteFailed.from_error(step, exc) from exc


def identifier(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise PhysicalTableError("invalid_physical_identity")
    return value


def timestamp(value):
    from metatables.api.backend.contracts.values import utc_timestamp

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, timezone.utc)
    return utc_timestamp(value)


def json_value(value):
    if isinstance(value, datetime):
        return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).isoformat()
    if isinstance(value, (date, UUID)):
        return str(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {str(k): json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(v) for v in value]
    return value


def logical_type(value):
    if isinstance(value, sa.Uuid):
        return "uuid"
    if isinstance(value, sa.JSON):
        return "json"
    if isinstance(value, sa.Boolean):
        return "bool"
    if isinstance(value, sa.DateTime):
        return "datetime"
    if isinstance(value, sa.Date):
        return "date"
    if isinstance(value, sa.Integer):
        return "int64"
    if isinstance(value, sa.Float):
        return "float64"
    if isinstance(value, sa.Numeric):
        return "decimal"
    if isinstance(value, sa.String):
        return "string"
    raise PhysicalIntrospectionError("unsupported_physical_type")


from metatables.api.backend.backends.relation_tables import RelationTables


class RelationalTables(RelationTables):
    def __init__(self, backend):
        self.backend = backend
        self.source = backend.source

    def validate_relations(self, connection, relations, writable):
        if self.source.execution_identity is None:
            self.backend.catalog.validate_relations(connection, relations, writable)

    def validate_registration(self, *, schema, contract, create):
        self.backend.catalog.physical_schema(self.source, schema)
        for column in contract.get("columns", []):
            self.backend.catalog.column_type(column)

    @contextmanager
    def connection(self, *, write, operation, error, unknown=None):
        require_data_source_access(self.source, access='write' if write else 'read')
        with self.backend.connection() as connection:
            from threading import Timer

            from metatables.contracts.transfer import remaining_seconds
            transaction = connection.begin()
            active_cursor = None
            def remember(conn, cursor, statement, parameters, context, many):
                nonlocal active_cursor
                remaining_seconds()
                active_cursor = cursor
            sa.event.listen(connection, "before_cursor_execute", remember)
            cancelled = False
            def cancel():
                nonlocal cancelled
                cancelled = True
                try:
                    self.backend.access.cancel(connection.connection, active_cursor)
                except Exception:
                    logger.warning("Physical operation cancellation failed", exc_info=True)
            timer = Timer(remaining_seconds(), cancel)
            timer.daemon = True
            timer.start()
            from metatables.contracts.transfer import on_disconnect
            unregister_cancel = on_disconnect(cancel)
            try:
                self.backend.catalog.configure_operation(connection, write=write)
                yield connection
            except SQLExecutionError as exc:
                transaction.rollback()
                if error is SQLExecutionError:
                    raise
                raise error(exc.code) from exc
            except SQLAlchemyError as cause:
                transaction.rollback()
                if error is TimeIndexWriteError:  # Outside the steps write_chunk names.
                    raise TimeIndexWriteFailed.from_error("prepare", cause) from cause
                code = {
                    PhysicalIndexStatisticsError: "time_index_statistics_failed",
                    PhysicalIntrospectionError: "physical_table_introspection_failed",
                    PhysicalTableDeleteError: "physical_table_delete_failed",
                    PhysicalTableError: "physical_table_creation_failed",
                    TimeIndexDeleteError: "physical_time_index_delete_failed",
                    TimeIndexQueryError: "physical_time_index_query_failed",
                    TimeIndexReadError: "time_index_tail_failed",
                    SQLExecutionError: "compiled_sql_database_error",
                }[error]
                raise (error(code=code) if error is SQLExecutionError else error(code)) from cause
            except BaseException:
                transaction.rollback()
                raise
            else:
                if write:
                    try:
                        transaction.commit()
                    except SQLAlchemyError as cause:
                        if unknown:
                            raise unknown() from cause
                        raise (
                            error(code="physical_commit_outcome_unknown")
                            if error is SQLExecutionError
                            else error("physical_commit_outcome_unknown")
                        ) from cause
                else:
                    transaction.rollback()
            finally:
                unregister_cancel()
                timer.cancel()
                timer.join()
                if cancelled and not connection.closed:
                    # The cancel may land after the last statement; never reuse it (ADR 0022).
                    connection.invalidate()

    def table(self, connection, schema, name, column_types=None):
        schema = self.backend.catalog.physical_schema(self.source, schema)
        if self.source.execution_identity is not None and column_types:
            return sa.Table(identifier(name), sa.MetaData(),
                *(sa.Column(column, self.backend.catalog.column_type({"data_type": kind}))
                  for column, kind in column_types.items()), schema=schema)
        table = sa.Table(identifier(name), sa.MetaData(), schema=schema, autoload_with=connection)
        # Reflection cannot recover JSON stored in NVARCHAR or UUID stored in
        # CHAR(32). Apply only the admitted logical types with dialect processors.
        for name, kind in (column_types or {}).items():
            if name in table.c and kind.lower() in {"json", "jsonb", "uuid", "bool", "boolean"}:
                table.c[name].type = self.backend.catalog.column_type({"data_type": kind})
        return table

    def introspect(self, *, physical_schema, physical_table_name):
        result = self.introspect_many(
            physical_tables=[(physical_schema, physical_table_name)]
        )[(physical_schema, physical_table_name)]
        if isinstance(result, PhysicalIntrospectionError):
            raise result
        return result

    def introspect_many(self, *, physical_tables):
        normalized = {
            (schema, name): (self.backend.catalog.physical_schema(self.source, schema), name)
            for schema, name in physical_tables
        }
        with self.connection(
            write=False, operation="meta_table_introspection", error=PhysicalIntrospectionError
        ) as connection:
            inspector = BatchInspector(sa.inspect(connection), normalized.values())
            results = {}
            for original, (schema, name) in normalized.items():
                try:
                    if not inspector.has_table(name, schema=schema):
                        raise PhysicalIntrospectionError("physical_table_not_found")
                    results[original] = self._snapshot(inspector, schema, name)
                except PhysicalIntrospectionError as exc:
                    results[original] = exc
            return results

    def _snapshot(self, inspector, schema, physical_table_name):
        columns = [
            dict(
                name=item["name"],
                data_type=logical_type(item["type"]),
                backend_type=re.split(r" COLLATE | CHARACTER SET ", str(item["type"]))[0],
                nullable=item["nullable"],
                ordinal_position=index + 1,
            )
            for index, item in enumerate(
                inspector.get_columns(physical_table_name, schema=schema)
            )
        ]
        indexes = [
            dict(
                name=item["name"],
                columns=item["column_names"],
                unique=item["unique"],
                method=None,
                expression=None,
            )
            for item in inspector.get_indexes(physical_table_name, schema=schema)
        ]
        constraints = []
        pk = inspector.get_pk_constraint(physical_table_name, schema=schema)
        if pk.get("constrained_columns"):
            constraints.append(
                dict(
                    name=pk.get("name"),
                    constraint_type="p",
                    source_columns=pk["constrained_columns"],
                )
            )
        for item in self.backend.catalog.unique_constraints(
            inspector, physical_table_name, schema
        ):
            constraints.append(
                dict(
                    name=item.get("name"),
                    constraint_type="u",
                    source_columns=item["column_names"],
                )
            )
            if not any(i["name"] == item.get("name") for i in indexes):
                indexes.append(
                    dict(
                        name=item.get("name"),
                        columns=item["column_names"],
                        unique=True,
                        method=None,
                        expression=None,
                    )
                )
        for item in inspector.get_foreign_keys(physical_table_name, schema=schema):
            constraints.append(
                dict(
                    name=item.get("name"),
                    constraint_type="f",
                    source_columns=item["constrained_columns"],
                    target_columns=item["referred_columns"],
                    target_schema_name=item.get("referred_schema") or schema,
                    target_table_name=item["referred_table"],
                    on_delete=(item.get("options", {}).get("ondelete") or "no action").lower(),
                )
            )
        return dict(
            dialect=self.backend.descriptor.dialect,
            schema_name=schema,
            table_name=physical_table_name,
            columns=columns,
            indexes=indexes,
            constraints=constraints,
        )

    def create(
        self,
        *,
        schema_name,
        table_name,
        contract,
        management_mode="platform_managed",
        foreign_key_targets=None,
        if_not_exists=True,
    ):
        if management_mode != "platform_managed":
            raise PhysicalTableError("external_table_creation_not_supported")
        self.validate_registration(schema=schema_name, contract=contract, create=True)
        schema = self.backend.catalog.physical_schema(self.source, schema_name)
        metadata = sa.MetaData()
        columns = []
        for item in contract["columns"]:
            generated = item.get("primary_key") and item["data_type"].lower() == "uuid"
            if item.get("server_default") and not generated:
                raise PhysicalTableError("unsupported_server_default")
            columns.append(
                sa.Column(
                    identifier(item["name"]),
                    self.backend.catalog.column_type(item),
                    primary_key=bool(item.get("primary_key")),
                    nullable=bool(item.get("nullable", True)),
                    unique=bool(item.get("unique")),
                    autoincrement=False,
                    server_default=sa.text(self.backend.catalog.uuid_default)
                    if generated
                    else None,
                )
            )
        table = sa.Table(identifier(table_name), metadata, *columns, schema=schema)
        with self.connection(
            write=True,
            operation="create_physical_table",
            error=PhysicalTableError,
            unknown=PhysicalTableOutcomeUnknown,
        ) as connection:
            for fk in contract.get("foreign_keys", []):
                target = (foreign_key_targets or {}).get(str(fk["target_meta_table_uid"]))
                if target is None:
                    raise PhysicalTableError("foreign_key_target_not_found")
                target_schema = self.backend.catalog.physical_schema(self.source, target[0])
                remote = sa.Table(
                    target[1],
                    metadata,
                    schema=target_schema,
                    autoload_with=connection,
                    extend_existing=True,
                )
                table.append_constraint(
                    sa.ForeignKeyConstraint(
                        fk["source_columns"],
                        [remote.c[name] for name in fk["target_columns"]],
                        name=fk.get("name"),
                        ondelete=self.backend.catalog.on_delete(fk.get("on_delete") or "restrict"),
                    )
                )
            for index in contract.get("indexes", []):
                if index.get("expression") or index.get("method") not in (None, "", "btree"):
                    raise PhysicalTableError("unsupported_index_expression")
                sa.Index(
                    index.get("name"),
                    *[table.c[name] for name in index["columns"]],
                    unique=bool(index.get("unique")),
                )
            try:
                table.create(connection, checkfirst=if_not_exists)
            except SQLAlchemyError as exc:
                # DDL can have committed before a later index/FK failed.
                raise PhysicalTableOutcomeUnknown() from exc
        return dict(
            created_or_already_exists=True,
            schema_name=schema,
            table_name=table_name,
            index_count=len(contract.get("indexes", [])),
        )

    def drop(self, *, physical_schema, physical_table_name):
        return self.drop_many(tables=[(physical_schema, physical_table_name)])

    def drop_many(self, *, tables):
        with self.connection(
            write=True,
            operation="drop_tables",
            error=PhysicalTableDeleteError,
            unknown=PhysicalTableDeleteOutcomeUnknown,
        ) as connection:
            relations = [self.table(connection, schema, name) for schema, name in tables]
            # Reverse topological order; never use CASCADE or disable FK checks.
            pending = {(t.schema, t.name): t for t in relations}
            inspector = sa.inspect(connection)
            while pending:
                parents = set()
                for key, table in pending.items():
                    for fk in inspector.get_foreign_keys(table.name, schema=table.schema):
                        parent = (fk.get("referred_schema") or table.schema, fk["referred_table"])
                        if parent != key:
                            parents.add(parent)
                leaves = set(pending) - parents
                if not leaves:
                    raise PhysicalTableDeleteError("cyclic_physical_dependencies")
                for key in leaves:
                    try:
                        pending.pop(key).drop(connection)
                    except SQLAlchemyError as exc:
                        raise PhysicalTableDeleteOutcomeUnknown() from exc

    def selection(
        self,
        table,
        *,
        time_index_name,
        identity_dimensions,
        start_date=None,
        end_date=None,
        great_or_equal=True,
        less_or_equal=True,
        dimension_filters=None,
        index_coordinates=None,
        dimension_range_map=None,
    ):
        dimensions = tuple(identity_dimensions)
        clauses = []
        time_column = table.c[time_index_name]
        if start_date is not None:
            value = self.backend.catalog.datetime_value(timestamp(start_date))
            clauses.append(time_column >= value if great_or_equal else time_column > value)
        if end_date is not None:
            value = self.backend.catalog.datetime_value(timestamp(end_date))
            clauses.append(time_column <= value if less_or_equal else time_column < value)
        for name, values in (dimension_filters or {}).items():
            if name not in dimensions or not isinstance(values, (list, tuple)) or len(values) > 100:
                raise TimeIndexQueryError("invalid_dimension_filter")
            if values:
                clauses.append(table.c[name].in_(values))

        def coordinate(item):
            if not isinstance(item, dict) or set(item) != set(dimensions):
                raise TimeIndexQueryError("invalid_index_coordinate")
            return sa.and_(*[table.c[name] == item[name] for name in dimensions])

        if index_coordinates:
            if len(index_coordinates) > 100:
                raise TimeIndexQueryError("invalid_index_coordinate")
            clauses.append(sa.or_(*[coordinate(item) for item in index_coordinates]))
        if dimension_range_map:
            if len(dimension_range_map) > 100:
                raise TimeIndexQueryError("invalid_dimension_range")
            alternatives = []
            for item in dimension_range_map:
                parts = [
                    coordinate(
                        item.get("coordinate", {n: item[n] for n in dimensions if n in item})
                    )
                ]
                for field, allowed, default in [
                    ("start_date", (">", ">="), ">="),
                    ("end_date", ("<", "<="), "<="),
                ]:
                    if item.get(field) is not None:
                        operand = item.get(field + "_operand", default)
                        if operand not in allowed:
                            raise TimeIndexQueryError("invalid_dimension_range")
                        parts.append(
                            time_column.op(operand)(
                                self.backend.catalog.datetime_value(timestamp(item[field]))
                            )
                        )
                alternatives.append(sa.and_(*parts))
            clauses.append(sa.or_(*alternatives))
        return clauses

    def query(
        self,
        *,
        physical_schema,
        physical_table_name,
        time_index_name,
        identity_dimensions,
        allowed_columns,
        columns=None,
        limit=500,
        offset=0,
        latest=False,
        column_types=None,
        **filters,
    ):
        if (
            type(limit) is not int
            or not 1 <= limit <= 10000
            or type(offset) is not int
            or not 0 <= offset <= 1000000
        ):
            raise TimeIndexQueryError("invalid_range_limit")
        with self.connection(
            write=False,
            operation="time_index_query",
            error=TimeIndexQueryError,
        ) as connection:
            table = self.table(connection, physical_schema, physical_table_name, column_types)
            self.validate_relations(connection, {(table.schema, table.name)}, set())
            selected = (
                list(dict.fromkeys([time_index_name, *identity_dimensions, *columns]))
                if columns
                else list(table.c.keys())
            )
            if allowed_columns and not set(selected) <= set(allowed_columns):
                raise TimeIndexQueryError("invalid_range_columns")
            clauses = self.selection(
                table,
                time_index_name=time_index_name,
                identity_dimensions=identity_dimensions,
                **filters,
            )
            if latest and identity_dimensions:
                rank = "_mt_rank"
                while rank in table.c:
                    rank += "_"
                query = (
                    sa.select(
                        table,
                        sa.func.row_number()
                        .over(
                            partition_by=[table.c[n] for n in identity_dimensions],
                            order_by=table.c[time_index_name].desc(),
                        )
                        .label(rank),
                    )
                    .where(*clauses)
                    .subquery()
                )
                statement = (
                    sa.select(*[query.c[n] for n in selected])
                    .where(query.c[rank] == 1)
                    .limit(10001)
                )
            else:
                statement = sa.select(*[table.c[n] for n in selected]).where(*clauses)
                ordering = (
                    [table.c[time_index_name].desc()]
                    if latest
                    else [table.c[n] for n in (time_index_name, *identity_dimensions)]
                )
                statement = statement.order_by(*ordering).limit(1 if latest else limit + 1)
                if not latest:
                    statement = statement.offset(offset)
            from .pages import sqlalchemy_page
            rows, has_more = sqlalchemy_page(connection, statement, 10000 if latest else limit, backend=self.backend, latest=latest)
            rows = [json_value(row) for row in rows]
        if latest:
            if len(rows) > 10000:
                raise TimeIndexQueryError("too_many_index_coordinates")
            return rows
        return dict(
            results=rows[:limit],
            returned_count=min(len(rows), limit),
            next_offset=offset + len(rows) if has_more else None,
            limit=limit,
            offset=offset,
        )

    def tail(
        self,
        *,
        physical_schema,
        physical_table_name,
        time_index_name,
        identity_dimensions,
        allowed_columns,
        dimension_filters,
        columns,
        limit,
        offset,
        ascending=False,
        column_types=None,
    ):
        if ascending:
            result = self.query(
                physical_schema=physical_schema,
                physical_table_name=physical_table_name,
                time_index_name=time_index_name,
                identity_dimensions=identity_dimensions,
                allowed_columns=allowed_columns,
                columns=columns,
                limit=limit,
                offset=offset,
                dimension_filters=dimension_filters,
                column_types=column_types,
            )
            return PhysicalSnapshotPage(
                tuple(result["results"]), limit, offset, result["next_offset"] is not None
            )
        if (
            type(limit) is not int
            or not 1 <= limit <= 500
            or type(offset) is not int
            or not 0 <= offset <= 1000000
        ):
            raise TimeIndexReadError("invalid_tail_limit")
        with self.connection(
            write=False,
            operation="time_index_tail",
            error=TimeIndexReadError,
        ) as connection:
            table = self.table(connection, physical_schema, physical_table_name, column_types)
            self.validate_relations(connection, {(table.schema, table.name)}, set())
            names = (
                list(dict.fromkeys([time_index_name, *identity_dimensions, *columns]))
                if columns
                else list(table.c.keys())
            )
            if allowed_columns and not set(names) <= set(allowed_columns):
                raise TimeIndexReadError("invalid_tail_columns")
            clauses = self.selection(
                table,
                time_index_name=time_index_name,
                identity_dimensions=identity_dimensions,
                dimension_filters=dimension_filters,
            )
            statement = (
                sa.select(*[table.c[n] for n in names])
                .where(*clauses)
                .order_by(
                    table.c[time_index_name].desc(), *[table.c[n] for n in identity_dimensions]
                )
                .limit(limit + 1)
                .offset(offset)
            )
            from .pages import sqlalchemy_page
            rows, has_more = sqlalchemy_page(connection, statement, limit, backend=self.backend)
        return PhysicalSnapshotPage(tuple(rows), limit, offset, has_more)

    def extrema(
        self, connection, table, time_index_name, dimensions, max_coordinates=10000,
        column_types=None,
    ):
        types = column_types or {}
        column = table.c[time_index_name]
        low, high = connection.execute(sa.select(sa.func.min(column), sa.func.max(column))).one()
        if high is None:
            return None
        progress, minimum = {}, {}
        if dimensions:
            names = [table.c[n] for n in dimensions]
            rows = connection.execute(
                sa.select(*names, sa.func.min(column), sa.func.max(column))
                .group_by(*names)
                .limit(max_coordinates + 1)
            ).all()
            if len(rows) > max_coordinates:
                raise PhysicalIndexStatisticsError("too_many_index_coordinates")
            for row in rows:
                upper, lower = progress, minimum
                for name, value in zip(dimensions[:-1], row):
                    upper = upper.setdefault(coordinate_key(value, types.get(name)), {})
                    lower = lower.setdefault(coordinate_key(value, types.get(name)), {})
                last = coordinate_key(row[len(dimensions) - 1], types.get(dimensions[-1]))
                upper[last] = json_value(row[-1])
                lower[last] = json_value(row[-2])
        return {
            "_GLOBAL_": {"min": json_value(low), "max": json_value(high)},
            "index_progress": progress,
            "index_min": minimum,
        }

    def statistics(
        self,
        *,
        physical_schema,
        physical_table_name,
        time_index_name,
        identity_dimensions,
        max_coordinates=10000,
        column_types=None,
    ):
        with self.connection(
            write=False,
            operation="time_index_statistics_refresh",
            error=PhysicalIndexStatisticsError,
        ) as connection:
            table = self.table(connection, physical_schema, physical_table_name)
            self.validate_relations(connection, {(table.schema, table.name)}, set())
            stats = self.extrema(
                connection, table, time_index_name, identity_dimensions, max_coordinates,
                column_types,
            )
        return PhysicalIndexStatistics(
            stats["_GLOBAL_"]["max"] if stats else None, stats["index_progress"] if stats else {}
        )

    def rebuild_statistics(
        self,
        *,
        physical_schema,
        physical_table_name,
        time_index_name,
        identity_dimensions,
        column_types=None,
    ):
        """A table's statistics rebuilt from its rows in a read-only transaction (#141).

        The shape of the native rebuild: an empty table has a null ``_GLOBAL_``. Read as
        the source's identity, the table is built from the catalog's ``column_types``.
        """
        with self.connection(
            write=False,
            operation="time_index_statistics_rebuild",
            error=PhysicalIndexStatisticsError,
        ) as connection:
            table = self.table(connection, physical_schema, physical_table_name, column_types)
            self.validate_relations(connection, {(table.schema, table.name)}, set())
            stats = self.extrema(
                connection, table, time_index_name, identity_dimensions,
                column_types=column_types,
            )
        return stats or {"_GLOBAL_": {"min": None, "max": None}, "index_progress": {}, "index_min": {}}

    @contextmanager
    def naming_missing_reference(self, physical_schema, physical_table_name, records):
        """Add the missing value to a foreign key's refusal of ``records`` (#157, #211).

        MySQL and SQL Server hide a foreign key from a caller who cannot read the table it
        references, but it belongs to the written table (ADR 0007), so the DataSource's own
        login looks the value up. It does so once the caller's connection is closed: one
        write never holds two connections to the server (ADR 0022).
        """
        from metatables.api.backend.backends.constraint_violations import (
            sqlalchemy_reference_violation,
        )

        try:
            yield
        except TimeIndexConstraintError as refused:
            if refused.kind != "foreign_key":
                raise
            cause, answer = refused.__cause__, refused
            try:
                with self.backend.as_data_source().tables.connection(
                    write=False, operation="time_index_reference_lookup",
                    error=PhysicalIntrospectionError,
                ) as connection:
                    table = sa.table(physical_table_name, schema=self.backend.catalog.physical_schema(
                        self.source, physical_schema))
                    answer = sqlalchemy_reference_violation(connection, table, records, refused)
            except Exception as exc:
                # The write's answer is known already; only the value stays unknown. The
                # error's text may hold rows, so only its kind is logged.
                logger.warning("Looking up a refused foreign key's value failed: %s", type(exc).__name__)
            raise answer from cause

    def write_chunk(
        self,
        *,
        physical_schema,
        physical_table_name,
        time_index_name,
        identity_dimensions,
        allowed_columns,
        records,
        overwrite,
        column_types=None,
    ):
        if type(overwrite) is not bool or not 1 <= len(records) <= 10000:
            raise TimeIndexWriteError("invalid_time_index_chunk")
        keys = (time_index_name, *identity_dimensions)
        columns = set(records[0])
        if len(columns) > 128 or not set(keys) <= columns or not columns <= set(allowed_columns):
            raise TimeIndexWriteError("invalid_time_index_columns")
        if any(set(row) != columns or any(row[n] is None for n in keys) for row in records):
            raise TimeIndexWriteError("invalid_time_index_identity")
        adapted = []
        with self.naming_missing_reference(
            physical_schema, physical_table_name, adapted,
        ), self.connection(
            write=True,
            operation="time_index_chunk_write",
            error=TimeIndexWriteError,
            unknown=TimeIndexWriteOutcomeUnknown,
        ) as connection:
            table = self.table(connection, physical_schema, physical_table_name, column_types)
            self.validate_relations(
                connection, {(table.schema, table.name)}, {(table.schema, table.name)}
            )
            with write_step("lock"):
                try:
                    self.backend.catalog.lock_table(connection, table)
                except SQLExecutionError as exc:
                    if exc.code != "physical_write_lock_unavailable":
                        raise
                    raise TimeIndexWriteFailed("lock", "lock_timeout") from exc
            keys = (time_index_name, *identity_dimensions)
            for record in records:
                if not set(keys) <= set(record) or not set(record) <= set(allowed_columns):
                    raise TimeIndexWriteError("invalid_chunk_columns")
                values = {}
                for name, value in record.items():
                    column = table.c[name]
                    if value is not None and isinstance(column.type, sa.DateTime):
                        value = self.backend.catalog.datetime_value(timestamp(value))
                    elif (
                        value is not None
                        and isinstance(column.type, sa.Date)
                        and isinstance(value, str)
                    ):
                        value = date.fromisoformat(value)
                    elif (
                        value is not None
                        and isinstance(column.type, sa.Uuid)
                        and not isinstance(value, UUID)
                    ):
                        value = UUID(value)
                    values[name] = value
                adapted.append(values)
            if overwrite:
                groups = {}
                for values in adapted:
                    coordinate = tuple(values[n] for n in identity_dimensions)
                    moment = values[time_index_name]
                    low, high = groups.get(coordinate, (moment, moment))
                    groups[coordinate] = min(low, moment), max(high, moment)
                with write_step("replace"):
                    for coordinate, (low, high) in groups.items():
                        connection.execute(
                            sa.delete(table).where(
                                *[
                                    table.c[n] == value
                                    for n, value in zip(identity_dimensions, coordinate)
                                ],
                                table.c[time_index_name] >= low,
                                table.c[time_index_name] <= high,
                            )
                        )
            with write_step("insert"):
                from metatables.api.backend.backends.constraint_violations import message_violation

                try:
                    connection.execute(sa.insert(table), adapted)
                except sa.exc.IntegrityError as exc:
                    violation = message_violation(str(exc.orig))
                    if violation is None:
                        raise
                    raise violation from exc
            with write_step("statistics"):
                stats = self.extrema(
                    connection, table, time_index_name, identity_dimensions,
                    column_types=column_types,
                )
        return TimeIndexWriteSnapshot(len(records), stats or {})

    def delete_tail(
        self,
        *,
        physical_schema,
        physical_table_name,
        time_index_name,
        identity_dimensions,
        after_date,
        dimension_filters,
        index_coordinates,
        dimension_range_map,
        column_types=None,
    ):
        if after_date is None and not any(
            [dimension_filters, index_coordinates, dimension_range_map]
        ):
            raise TimeIndexDeleteError("after_date_or_dimension_scope_required")
        with self.connection(
            write=True,
            operation="time_index_delete_after_date",
            error=TimeIndexDeleteError,
            unknown=TimeIndexDeleteOutcomeUnknown,
        ) as connection:
            table = self.table(connection, physical_schema, physical_table_name)
            self.validate_relations(
                connection, {(table.schema, table.name)}, {(table.schema, table.name)}
            )
            self.backend.catalog.lock_table(connection, table)
            clauses = self.selection(
                table,
                time_index_name=time_index_name,
                identity_dimensions=identity_dimensions,
                start_date=after_date,
                dimension_filters=dimension_filters,
                index_coordinates=index_coordinates,
                dimension_range_map=dimension_range_map,
            )
            if not clauses:
                raise TimeIndexDeleteError("delete_scope_required")
            result = connection.execute(sa.delete(table).where(*clauses))
            count = result.rowcount
            stats = self.extrema(
                connection, table, time_index_name, identity_dimensions,
                column_types=column_types,
            )
        return TimeIndexDeleteSnapshot(count, stats is None, stats)


class RelationalBackend:
    def has_timescale(self, *, resolve_host=None):
        return False

    def __init__(self, source, descriptor):
        self.source, self.descriptor = source, descriptor
        self.catalog = descriptor.catalog
        self.tables = RelationalTables(self)
        self.sql = RestrictedSQL(self)
        self.access = self.access_type(self)

    def as_data_source(self):
        """The same backend with the DataSource's own login instead of the caller's."""
        return type(self)(replace(self.source, execution_identity=None), self.descriptor)

    @contextmanager
    def connection(self):
        if self.source.status != "AVAILABLE":
            raise PhysicalConnectionUnavailable()
        from metatables.api.backend.backends.connection_pool import pooled_engine

        try:
            source = self.source
            if source.execution_identity is not None:
                source = replace(source, connection=self.access.caller_settings(source.execution_identity))
            # One engine per (DataSource, login), counted against the server's cap.
            # A login role's connection closes after each use: these drivers cannot
            # reset its session, and SQL Server may keep its role memberships
            # (ADR 0022). The DataSource's own login is reused.
            engine = pooled_engine(source, self.catalog, reuse=source is self.source)
        except ImportError as exc:
            from metatables.api.backend.integrations.runtime_data_sources import (
                DataSourceIntegrationError,
            )

            raise DataSourceIntegrationError(
                f"{self.source.class_type}_driver_unavailable"
            ) from exc
        try:
            with engine.connect() as connection:
                try:
                    yield connection
                except BaseException:
                    # An errored or cancelled use is closed, never reused.
                    if not connection.closed:
                        connection.invalidate()
                    raise
        except SQLAlchemyError as exc:
            raise PhysicalConnectionUnavailable() from exc

    def validate(self):
        return self.descriptor.validate_connection(self.source)


class MySQLBackend(RelationalBackend):
    from metatables.api.backend.backends.hosted_access import MySQLAccess as access_type


class MSSQLBackend(RelationalBackend):
    from metatables.api.backend.backends.hosted_access import MSSQLAccess as access_type
