"""Shared relation discovery and generated reads, with physical dialect adapters.

The only user selection language is the typed ReadRelation contract. Reflection
and SELECT use dedicated read connections; catalog writes belong to the service.
"""

import json
import logging
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from threading import Timer
from time import monotonic
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine.reflection import ObjectKind, ObjectScope
from sqlalchemy.exc import SQLAlchemyError

from metatables.api.backend.backends.restricted_sql import json_value
from metatables.api.backend.domain.data_source_rules import require_data_source_access

logger = logging.getLogger(__name__)


class RelationError(ValueError):
    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass(frozen=True)
class RelationContext:
    deadline: float
    runtime_database_identity: tuple | None = None

    @classmethod
    def start(cls, milliseconds=60000):
        from metatables.contracts.transfer import remaining_seconds
        return cls(monotonic() + remaining_seconds(milliseconds / 1000))

    def remaining(self):
        value = int((self.deadline - monotonic()) * 1000)
        if value <= 0:
            raise RelationError("relation_deadline_exceeded", 504)
        return value


@dataclass
class RelationSnapshotBatch:
    snapshots: dict[str, dict]
    failures: dict[str, RelationError]


SYSTEM_SCHEMAS = frozenset({"metatables", "auto_ontology", "information_schema", "sys", "mysql", "performance_schema"})


def catalog_table(schema, name, default=None):
    """Whether the name is one of the catalog's own tables. A namespace may have a table of
    the same name: the catalog is never in one (ADR 0042)."""
    from metatables.api.backend.persistence.models import Base

    # SQL Server ignores blanks at the end of a name.
    return (schema or "").strip().lower() in {
        "", "public", "main", "dbo", (default or "").lower()} and name.strip().lower() in (
        set(Base.metadata.tables) | {"metatables_catalog_version", "metatables_bootstrap_progress"})


def protected(schema, name, default=None):
    """``default`` is the DataSource's own schema, where MySQL and SQL Server keep the catalog."""
    return (
        catalog_table(schema, name, default)
        or name.lower().startswith("sqlite_")
        or (schema or "").strip().lower().startswith(("pg_", "_timescaledb_"))
        or (schema or "").strip().lower() in SYSTEM_SCHEMAS
    )


def logical_type(value):
    from metatables.api.backend.backends.relational import logical_type as scalar_type

    if isinstance(value, sa.ARRAY):
        return "json"
    if isinstance(value, sa.LargeBinary):
        return "binary"
    if isinstance(value, sa.Time):
        return "time"
    try:
        return scalar_type(value)
    except Exception as exc:
        raise RelationError("unsupported_physical_type") from exc


def wire_value(value):
    from base64 import b64encode
    from datetime import time

    if isinstance(value, (bytes, bytearray, memoryview)):
        return b64encode(bytes(value)).decode("ascii")
    if isinstance(value, time):
        return value.isoformat()
    value = json_value(value)
    if isinstance(value, dict):
        return {str(k): wire_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [wire_value(v) for v in value]
    if value is not None and not isinstance(value, (str, int, float, bool)):
        raise RelationError("unsupported_physical_value")
    return value


def bounded_json(value, maximum, code):
    if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > maximum:
        raise RelationError(code, 422)
    return value


def filter_value(value, kind):
    """Validate scalar predicate values before handing them to a database driver."""
    if value is None:
        return None
    try:
        if kind in {"json", "binary"}:
            raise ValueError("Use null predicates for non-scalar columns")
        if kind in {"bool", "boolean"}:
            if type(value) is not bool:
                raise ValueError()
            return value
        if kind in {"int64", "int32", "int16", "int8", "int"}:
            if type(value) is not int:
                raise ValueError()
            return value
        if kind in {"decimal", "float64", "float32", "float", "numeric"}:
            if isinstance(value, (bool, dict, list)):
                raise ValueError()
            number = Decimal(str(value))
            if not number.is_finite():
                raise ValueError()
            return number if kind in {"decimal", "numeric"} else float(number)
        if not isinstance(value, str) or len(value) > 8192:
            raise ValueError()
        if kind == "datetime":
            return datetime.fromisoformat(value)
        if kind == "date":
            return date.fromisoformat(value)
        if kind == "time":
            from datetime import time

            return time.fromisoformat(value)
        if kind == "uuid":
            return str(UUID(value))
        return value
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise RelationError("invalid_relation_filter", 422) from exc


class RelationAdapter:
    def __init__(self, backend):
        self.backend, self.source = backend, backend.source

    def configure(self, connection, context):
        pass

    def cancel(self, connection, cursor):
        if cursor is not None:
            cursor.cancel()

    def open_reader(self, resources):
        return self.backend.catalog.open_reader(self.source, resources)

    def database_identity(self, connection):
        raise RelationError("database_identity_unavailable")

    def require_external(self, connection, context):
        identity = self.database_identity(connection)
        if not identity or any(part is None for part in identity):
            raise RelationError("database_identity_unavailable")
        if identity == context.runtime_database_identity or self.catalog_present(connection):
            raise RelationError("external_source_is_runtime_catalog")

    @contextmanager
    def connection(self, context):
        require_data_source_access(self.source, access="read")
        if self.source.status != "AVAILABLE":
            raise RelationError("data_source_unavailable", 503)
        with ExitStack() as resources:
            engine = self.open_reader(resources)
            resources.callback(engine.dispose)
            try:
                connection = engine.connect()
            except SQLAlchemyError as exc:
                raise RelationError("relation_access_failed", 503) from exc
            with connection:
                cursor = None
                timed_out = False

                def remember(conn, current, statement, parameters, execution_context, many):
                    nonlocal cursor
                    context.remaining()
                    cursor = current

                sa.event.listen(connection, "before_cursor_execute", remember)

                def cancel():
                    nonlocal timed_out
                    timed_out = True
                    try:
                        self.cancel(connection, cursor)
                    except Exception:
                        logger.warning("Relation read cancellation failed", exc_info=True)

                timer = Timer(context.remaining() / 1000, cancel)
                timer.daemon = True
                timer.start()
                from metatables.contracts.transfer import on_disconnect
                unregister_cancel = on_disconnect(cancel)
                try:
                    self.configure(connection, context)
                    yield connection
                    context.remaining()
                except SQLAlchemyError as exc:
                    raise RelationError(
                        "relation_deadline_exceeded" if timed_out else "relation_access_failed",
                        504 if timed_out else 503,
                    ) from exc
                finally:
                    unregister_cancel()
                    timer.cancel()
                    timer.join()
                    connection.rollback()

    def schema(self, schema):
        return self.backend.catalog.registration_schema(self.source, schema) or None

    def physical_schema(self, schema):
        return schema

    def catalog_present(self, connection):
        inspector = sa.inspect(connection)
        return inspector.has_table("credential_vault", schema=inspector.default_schema_name)

    def discover(self, connection, schema, inspector=None):
        schema = self.physical_schema(schema)
        inspector = inspector if inspector is not None else sa.inspect(connection)
        relations = {name: "table" for name in inspector.get_table_names(schema=schema)}
        relations.update({name: "view" for name in inspector.get_view_names(schema=schema)})
        default = self.source.connection.default_schema
        return {name: kind for name, kind in relations.items() if not protected(schema, name, default)}

    def unique_constraints(self, inspector, options):
        return inspector.get_multi_unique_constraints(**options)

    def inspect_many(self, inspector, schema, names, visible):
        """Reflect a selection on one Inspector, retaining its dialect metadata cache.

        PostgreSQL and MSSQL use native bulk catalog queries. Dialects that
        reflect individual definitions (MySQL/SQLite) reuse the same connection
        and cached definitions across columns, keys and indexes.
        """
        if not names:
            return RelationSnapshotBatch({}, {})
        physical_schema = self.physical_schema(schema)
        unreflectable = {}
        options = dict(
            schema=physical_schema, filter_names=names, kind=ObjectKind.ANY,
            scope=ObjectScope.ANY, unreflectable=unreflectable,
        )
        # Names have already been admitted by discovery. ANY avoids redundant
        # name discovery in SQLAlchemy's per-object reflection fallback.
        columns = inspector.get_multi_columns(**options)
        comments = {}
        if inspector.dialect.supports_comments:
            try:
                comments = inspector.get_multi_table_comment(**options)
            except NotImplementedError:
                comments = {}
        table_names = [name for name in names if visible[name] == "table"]
        keys, indexes, unique, foreign_keys = {}, {}, {}, {}
        if table_names:
            options = {**options, "filter_names": table_names}
            keys = inspector.get_multi_pk_constraint(**options)
            indexes = inspector.get_multi_indexes(**options)
            unique = self.unique_constraints(inspector, options)
            foreign_keys = inspector.get_multi_foreign_keys(**options)
        result = RelationSnapshotBatch({}, {})
        for name in names:
            key = (physical_schema, name)
            if key in unreflectable or not columns.get(key):
                result.failures[name] = RelationError("relation_metadata_unavailable")
                continue
            try:
                result.snapshots[name] = self.snapshot(
                    inspector.bind, schema, name, visible[name], columns[key],
                    keys.get(key, {}).get("constrained_columns") or [],
                    indexes.get(key, []), unique.get(key, []), foreign_keys.get(key, []),
                    comment=(comments.get(key) or {}).get("text"),
                )
            except RelationError as exc:
                result.failures[name] = exc
        return result

    def snapshot(self, connection, schema, name, kind, columns, keys, indexes, unique, foreign_keys,
                 comment=None):
        by_name = {}
        for index in [*indexes, *[{**item, "unique": True} for item in unique]]:
            names = index.get("column_names") or []
            if names and all(names):
                key = index.get("name") or "unique_" + "_".join(names)
                by_name[key] = dict(name=key, columns=names, unique=bool(index.get("unique")))
        singles = {
            item["columns"][0]
            for item in by_name.values()
            if item["unique"] and len(item["columns"]) == 1
        }
        result = dict(
            schema_name=schema or "",
            table_name=name,
            relation_kind=kind,
            dialect=connection.dialect.name,
            **({"comment": comment} if comment else {}),
            columns=[
                dict(
                    name=c["name"],
                    data_type=logical_type(c["type"]),
                    backend_type=str(c["type"]),
                    nullable=c.get("nullable", True),
                    primary_key=c["name"] in keys,
                    unique=c["name"] in singles,
                    ordinal_position=i,
                    **({"description": c["comment"]} if c.get("comment") else {}),
                )
                for i, c in enumerate(columns)
            ],
            indexes=list(by_name.values()),
            foreign_keys=[
                dict(
                    name=f.get("name") or "fk_" + "_".join(f["constrained_columns"]),
                    source_columns=f["constrained_columns"],
                    target_schema=f.get("referred_schema") or schema or "",
                    target_table=f["referred_table"],
                    target_columns=f["referred_columns"],
                    on_delete=(f.get("options", {}).get("ondelete") or "no action").lower(),
                )
                for f in foreign_keys
            ],
        )
        return bounded_json(result, 262144, "relation_metadata_limit_exceeded")

    def validate_reads(self, connection, snapshots):
        # Each zero-row subquery binds every selected column for permission and
        # view validation. A constant outer projection makes different physical
        # shapes compatible in one UNION ALL, without reading application rows.
        statements = []
        for snapshot in snapshots:
            table = sa.table(
                snapshot["table_name"],
                *[sa.column(c["name"]) for c in snapshot["columns"]],
                schema=self.physical_schema(snapshot["schema_name"]),
            )
            statements.append(
                sa.select(sa.literal_column("1")).select_from(sa.select(table).limit(0).subquery())
            )
        with connection.execute(sa.union_all(*statements)):
            pass

    def relation_identity(self, connection, identity, table):
        return identity

    def validate_runtime_view(self, connection, schema, name):
        raise RelationError("runtime_view_security_unverified")


class PostgreSQLRelations(RelationAdapter):
    def database_identity(self, connection):
        return (
            "postgresql",
            *connection.exec_driver_sql(
                "SELECT current_database(), COALESCE(inet_server_addr()::text, 'local-socket'), COALESCE(inet_server_port(), current_setting('port')::int)"
            ).one(),
        )

    def configure(self, connection, context):
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        connection.exec_driver_sql(f"SET LOCAL statement_timeout = {context.remaining()}")

    def cancel(self, connection, cursor):
        connection.connection.driver_connection.cancel()

    def catalog_present(self, connection):
        return sa.inspect(connection).has_table("credential_vault", schema="metatables")

    def validate_runtime_view(self, connection, schema, name):
        pending, seen = [(schema, name)], set()
        while pending:
            schema, name = pending.pop()
            if (schema, name) in seen:
                continue
            seen.add((schema, name))
            if protected(schema, name):
                raise RelationError("protected_view_dependency")
            row = connection.execute(
                sa.text(
                    "SELECT c.oid, c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=:schema AND c.relname=:name"
                ),
                dict(schema=schema, name=name),
            ).first()
            if row is None or row.relkind not in {"r", "p", "v"}:
                raise RelationError("unsupported_view_dependency")
            if row.relkind != "v":
                continue
            unsafe = connection.execute(
                sa.text(
                    "SELECT 1 FROM pg_rewrite r JOIN pg_depend d ON d.objid=r.oid AND d.classid='pg_rewrite'::regclass JOIN pg_proc p ON d.refclassid='pg_proc'::regclass AND p.oid=d.refobjid JOIN pg_namespace n ON n.oid=p.pronamespace WHERE r.ev_class=:oid AND (p.prosecdef OR n.nspname <> 'pg_catalog') LIMIT 1"
                ),
                dict(oid=row.oid),
            ).first()
            if unsafe:
                raise RelationError("unsafe_view_routine")
            dependencies = connection.execute(
                sa.text(
                    "SELECT DISTINCT n.nspname, c.relname FROM pg_rewrite r JOIN pg_depend d ON d.objid=r.oid AND d.classid='pg_rewrite'::regclass JOIN pg_class c ON d.refclassid='pg_class'::regclass AND c.oid=d.refobjid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE r.ev_class=:oid AND c.oid<>:oid"
                ),
                dict(oid=row.oid),
            ).all()
            pending.extend(tuple(row) for row in dependencies)


class SQLiteRelations(RelationAdapter):
    def database_identity(self, connection):
        from pathlib import Path

        # Fetch every row: an unfinished statement stays active on the pooled connection,
        # and a later interrupt() there also aborts that connection's ROLLBACK.
        database = next(
            row[2] for row in connection.exec_driver_sql("PRAGMA database_list").all() if row[1] == "main"
        )
        stat = Path(database).stat()
        return ("sqlite", stat.st_dev, stat.st_ino)

    def open_reader(self, resources):
        from urllib.parse import quote

        # query_only protects statements after connection; mode=ro also prevents
        # SQLite from silently creating a missing database while connecting.
        path = quote(str(self.source.connection.path.resolve()), safe="/")
        return sa.create_engine(
            sa.URL.create("sqlite", database=f"file:{path}", query={"mode": "ro", "uri": "true"}),
            connect_args={"check_same_thread": False, "timeout": 15},
        )

    def physical_schema(self, schema):
        if schema not in (None, "", "public"):
            raise RelationError("unsupported_sqlite_schema", 422)
        return None

    def relation_identity(self, connection, identity, table):
        # This admission is private to a server-generated SELECT. SQLite's origin
        # strings can also name a caller CTE, so never install these dependency
        # privileges in the arbitrary-SQL caller identity.
        if table.table_contract.get("physical", {}).get("relation_kind") != "view":
            return identity
        import sqlite3
        from dataclasses import replace

        dependencies = set()
        raw = connection.connection.driver_connection

        def authorize(action, first, second, database, origin):
            if action == sqlite3.SQLITE_READ:
                if database != "main" or protected("", first):
                    return sqlite3.SQLITE_DENY
                dependencies.add(("main", first))
            return sqlite3.SQLITE_OK

        raw.set_authorizer(authorize)
        try:
            raw.execute(
                'SELECT * FROM "' + table.physical_table_name.replace('"', '""') + '" LIMIT 0'
            ).fetchall()
        finally:
            raw.set_authorizer(None)
        return replace(identity, readable=identity.readable | frozenset(dependencies))

    def configure(self, connection, context):
        raw = connection.connection.driver_connection
        raw.execute("PRAGMA query_only=ON")
        raw.execute("PRAGMA trusted_schema=OFF")
        raw.set_progress_handler(lambda: int(monotonic() >= context.deadline), 1000)

    def cancel(self, connection, cursor):
        connection.connection.driver_connection.interrupt()

    def validate_runtime_view(self, connection, schema, name):
        import sqlite3

        raw = connection.connection.driver_connection

        def authorize(action, first, second, database, origin):
            if action == sqlite3.SQLITE_READ and (database != "main" or protected("", first)):
                return sqlite3.SQLITE_DENY
            if action not in {
                sqlite3.SQLITE_SELECT,
                sqlite3.SQLITE_READ,
                sqlite3.SQLITE_FUNCTION,
                sqlite3.SQLITE_RECURSIVE,
            }:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        raw.set_authorizer(authorize)
        try:
            raw.execute('SELECT * FROM "' + name.replace('"', '""') + '" LIMIT 0').fetchall()
        except sqlite3.DatabaseError as exc:
            raise RelationError("unsafe_view_dependency") from exc
        finally:
            raw.set_authorizer(None)


class MySQLRelations(RelationAdapter):
    def database_identity(self, connection):
        return ("mysql", *connection.exec_driver_sql("SELECT @@server_uuid, DATABASE()").one())

    def configure(self, connection, context):
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        connection.exec_driver_sql(f"SET SESSION MAX_EXECUTION_TIME = {context.remaining()}")

    def cancel(self, connection, cursor):
        with connection.engine.connect() as cancellation:
            cancellation.exec_driver_sql(
                f"KILL QUERY {int(connection.connection.driver_connection.thread_id())}"
            )

    def validate_runtime_view(self, connection, schema, name):
        pending, seen = [(schema, name)], set()
        while pending:
            schema, name = pending.pop()
            if (schema, name) in seen:
                continue
            seen.add((schema, name))
            database = self.source.connection.database_name
            if protected(schema, name, database) or schema != database and not connection.execute(
                sa.text(
                    f"SELECT 1 FROM {connection.dialect.identifier_preparer.quote(database)}.namespace "
                    "WHERE name=:schema AND data_source_uid=:source AND container IN ('managed', 'external')"
                ),
                dict(schema=schema, source=self.source.uid.hex),
            ).first():
                raise RelationError("protected_view_dependency")
            row = connection.execute(
                sa.text(
                    "SELECT TABLE_TYPE FROM information_schema.TABLES WHERE TABLE_SCHEMA=:schema AND TABLE_NAME=:name"
                ),
                dict(schema=schema, name=name),
            ).scalar()
            if row == "BASE TABLE":
                continue
            if row != "VIEW":
                raise RelationError("unsupported_view_dependency")
            # A view owner must be visible; absent definitions cannot establish safety.
            definition = connection.execute(
                sa.text(
                    "SELECT VIEW_DEFINITION FROM information_schema.VIEWS WHERE TABLE_SCHEMA=:schema AND TABLE_NAME=:name"
                ),
                dict(schema=schema, name=name),
            ).scalar()
            if not definition:
                raise RelationError("view_definition_unavailable")
            if connection.execute(
                sa.text(
                    "SELECT 1 FROM information_schema.VIEW_ROUTINE_USAGE WHERE TABLE_SCHEMA=:schema AND TABLE_NAME=:name LIMIT 1"
                ),
                dict(schema=schema, name=name),
            ).first():
                raise RelationError("unsafe_view_routine")
            pending.extend(
                tuple(row)
                for row in connection.execute(
                    sa.text(
                        "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.VIEW_TABLE_USAGE WHERE VIEW_SCHEMA=:schema AND VIEW_NAME=:name"
                    ),
                    dict(schema=schema, name=name),
                )
            )


class MSSQLRelations(RelationAdapter):
    def unique_constraints(self, inspector, options):
        # SQL Server's reflected indexes already include unique constraints.
        # Its unique-constraint Inspector method is not implemented.
        return {}

    def database_identity(self, connection):
        return (
            "mssql",
            *connection.exec_driver_sql(
                "SELECT CONVERT(nvarchar(128), SERVERPROPERTY('ServerName')), DB_ID(), DB_NAME()"
            ).one(),
        )

    def configure(self, connection, context):
        connection.connection.driver_connection.timeout = max(1, context.remaining() // 1000)
        connection.exec_driver_sql(f"SET LOCK_TIMEOUT {context.remaining()}")

    def validate_runtime_view(self, connection, schema, name):
        pending, seen = [(schema, name)], set()
        while pending:
            schema, name = pending.pop()
            if (schema, name) in seen:
                continue
            seen.add((schema, name))
            if protected(schema, name, self.source.connection.default_schema):
                raise RelationError("protected_view_dependency")
            row = connection.execute(
                sa.text(
                    "SELECT o.object_id, o.type FROM sys.objects o JOIN sys.schemas s ON s.schema_id=o.schema_id WHERE s.name=:schema AND o.name=:name"
                ),
                dict(schema=schema, name=name),
            ).first()
            if not row or row.type.strip() not in {"U", "V"}:
                raise RelationError("unsupported_view_dependency")
            if row.type.strip() == "U":
                continue
            if (
                connection.execute(
                    sa.text("SELECT definition FROM sys.sql_modules WHERE object_id=:uid"),
                    dict(uid=row.object_id),
                ).scalar()
                is None
            ):
                raise RelationError("view_definition_unavailable")
            dependencies = connection.execute(
                sa.text(
                    "SELECT d.referenced_server_name, d.referenced_database_name, d.referenced_id, s.name, o.name, o.type FROM sys.sql_expression_dependencies d LEFT JOIN sys.objects o ON o.object_id=d.referenced_id LEFT JOIN sys.schemas s ON s.schema_id=o.schema_id WHERE d.referencing_id=:uid"
                ),
                dict(uid=row.object_id),
            ).all()
            for server, database, uid, target_schema, target, kind in dependencies:
                if server or database or uid is None or kind.strip() not in {"U", "V"}:
                    raise RelationError("unsupported_view_dependency")
                pending.append((target_schema, target))


class RelationInspection:
    """One read connection and one discovery result for a selection and FK closure."""

    def __init__(self, adapter, connection, schema, context, external):
        self.adapter, self.connection = adapter, connection
        self.schema, self.context, self.external = schema, context, external
        self.inspector = sa.inspect(connection)
        self.visible = adapter.discover(connection, schema, self.inspector)

    def inspect(self, names, *, check_read=True):
        result = RelationSnapshotBatch({}, {})
        selected = []
        for name in dict.fromkeys(names):
            if name not in self.visible:
                result.failures[name] = RelationError("relation_not_found", 404)
            else:
                selected.append(name)
        self.context.remaining()
        reflected = self.adapter.inspect_many(
            self.inspector, self.schema, selected, self.visible
        )
        result.failures.update(reflected.failures)
        for name, snapshot in reflected.snapshots.items():
            self.context.remaining()
            try:
                if not self.external and self.visible[name] == "view":
                    self.adapter.validate_runtime_view(self.connection, self.schema, name)
            except RelationError as exc:
                if exc.status == 504:
                    raise
                result.failures[name] = exc
            except SQLAlchemyError as error:
                logger.warning("Relation snapshot failed", exc_info=True)
                self.context.remaining()
                if self.connection.invalidated:
                    raise RelationError("relation_access_failed", 503) from error
                self.reset_transaction()
                result.failures[name] = RelationError("relation_access_failed", 503)
            else:
                result.snapshots[name] = snapshot
        if check_read and result.snapshots:
            failures = self.check_reads(list(result.snapshots.values()))
            result.failures.update(failures)
            for name in failures:
                del result.snapshots[name]
        self.context.remaining()
        return result

    def reset_transaction(self):
        # A denied SELECT may abort a PostgreSQL transaction. Restore the
        # read-only settings before checking the remaining relations.
        self.connection.rollback()
        self.adapter.configure(self.connection, self.context)

    def check_reads(self, snapshots):
        self.context.remaining()
        try:
            self.adapter.validate_reads(self.connection, snapshots)
        except SQLAlchemyError as exc:
            logger.warning("Relation read validation failed", exc_info=True)
            self.context.remaining()
            if self.connection.invalidated:
                raise RelationError("relation_access_failed", 503) from exc
            self.reset_transaction()
            if len(snapshots) == 1:
                return {snapshots[0]["table_name"]: RelationError("relation_access_failed", 503)}
            # Isolate denied/broken relations only on failure. The normal path
            # checks the entire batch with one round trip.
            middle = len(snapshots) // 2
            return self.check_reads(snapshots[:middle]) | self.check_reads(snapshots[middle:])
        return {}


class RelationTables:
    @property
    def relations(self):
        from metatables.api.backend.backends.registry import backend_for

        backend = backend_for(self.source)
        return backend.descriptor.relation_adapter(backend)

    def context_for_catalog(self, session, context):
        from dataclasses import replace

        adapter = self.relations
        connection = session.connection()
        if connection.dialect.name != adapter.backend.descriptor.dialect:
            return context
        return replace(context, runtime_database_identity=adapter.database_identity(connection))

    def discover_relations(self, *, schema=None, context, external=False):
        with self.inspect_relations(schema=schema, context=context, external=external) as reader:
            return reader.schema or "", reader.visible

    @contextmanager
    def inspect_relations(self, *, schema=None, context, external=False):
        adapter = self.relations
        schema = adapter.schema(schema)
        with adapter.connection(context) as connection:
            if external:
                adapter.require_external(connection, context)
            yield RelationInspection(adapter, connection, schema, context, external)

    def introspect_relations(self, *, schema, names, context, external=False, check_read=True):
        with self.inspect_relations(schema=schema, context=context, external=external) as reader:
            batch = reader.inspect(names, check_read=check_read)
            if batch.failures:
                raise next(iter(batch.failures.values()))
            return batch.snapshots

    def read_relation(self, *, table, selection, admission, context):
        adapter = self.relations
        schema = adapter.physical_schema(adapter.schema(table.physical_schema))
        columns = table.table_contract["columns"]
        allowed = {column["name"]: column for column in columns}
        selected = selection.columns or list(allowed)
        referenced = [
            *selected,
            *(p.column for p in selection.filters),
            *(o.column for o in selection.order_by),
        ]
        if any(name not in allowed for name in referenced):
            raise RelationError("unknown_relation_column", 422)
        relation = sa.table(
            table.physical_table_name, *[sa.column(c) for c in allowed], schema=schema
        )
        statement = sa.select(*[relation.c[name] for name in selected])
        operations = {
            "eq": lambda c, v: c == v,
            "ne": lambda c, v: c != v,
            "lt": lambda c, v: c < v,
            "le": lambda c, v: c <= v,
            "gt": lambda c, v: c > v,
            "ge": lambda c, v: c >= v,
            "in": lambda c, v: c.in_(v),
            "is_null": lambda c, v: c.is_(None) if v else c.is_not(None),
        }
        for item in selection.filters:
            value = item.value
            if item.operator == "in":
                if not isinstance(value, list) or not 1 <= len(value) <= 1000:
                    raise RelationError("invalid_relation_filter", 422)
                value = [filter_value(v, allowed[item.column]["data_type"]) for v in value]
            elif item.operator == "is_null":
                if type(value) is not bool:
                    raise RelationError("invalid_relation_filter", 422)
            else:
                value = filter_value(value, allowed[item.column]["data_type"])
            statement = statement.where(operations[item.operator](relation.c[item.column], value))
        for item in selection.order_by:
            statement = statement.order_by(
                relation.c[item.column].desc()
                if item.direction == "desc"
                else relation.c[item.column].asc()
            )
        # SQL Server requires ordering for OFFSET. A constant produces an explicitly
        # unstable preview for keyless/unordered relations on every engine.
        if not selection.order_by:
            statement = statement.order_by(sa.literal_column("(SELECT 0)"))
        statement = statement.limit(selection.limit + 1).offset(selection.offset)
        with adapter.connection(context) as connection:
            if admission is None:
                adapter.require_external(connection, context)
                from .pages import sqlalchemy_page
                rows, has_more = sqlalchemy_page(connection, statement, selection.limit, backend=adapter.backend)
            else:
                admission = adapter.relation_identity(connection, admission, table)
                compiled = statement.compile(
                    dialect=connection.dialect, compile_kwargs={"render_postcompile": True}
                )
                params = compiled.params
                if compiled.positiontup:
                    params = [params[key] for key in compiled.positiontup]
                result = adapter.backend.sql.execute(
                    identity=admission,
                    sql_text=str(compiled),
                    parameters=params,
                    max_rows=selection.limit,
                    statement_timeout_ms=context.remaining(),
                )
                rows, has_more = result["rows"], result["truncated"]
        rows = [wire_value(row) for row in rows]
        return bounded_json(
            dict(
                rows=rows[: selection.limit],
                columns=selected,
                has_more=has_more,
                next_offset=selection.offset + len(rows) if has_more else None,
                limit=selection.limit,
                offset=selection.offset,
            ),
            8_388_608,
            "relation_result_limit_exceeded",
        )
