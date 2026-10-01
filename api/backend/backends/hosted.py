"""MySQL and SQL Server catalog/driver mechanics."""

import re
import ssl
from contextlib import contextmanager
from datetime import timezone
from hashlib import sha256

import sqlalchemy as sa
from sqlalchemy.dialects import mssql, mysql

from api.backend.backends.catalog import PostgreSQLCatalog
from api.backend.backends.contracts import (
    CatalogConfigurationError,
    PhysicalTableError,
    SQLExecutionError,
)


class HostedCatalog(PostgreSQLCatalog):
    def initialize_namespace(self, connection):
        pass

    @contextmanager
    def application_migration_connection(self, engine):
        with self.migration_connection(engine) as connection:
            yield connection

    def registration_schema(self, source, name):
        return self.physical_schema(source, name)

    def unique_constraints(self, inspector, table, schema=None):
        return inspector.get_unique_constraints(table, schema=schema)

    def physical_schema(self, source, schema):
        return schema or source.connection.default_schema

    def datetime_value(self, value):
        return value

    def column_type(self, column):
        logical = column["data_type"].lower()
        backend = (column.get("backend_type") or "").lower()
        string = re.fullmatch(r"n?(?:var)?char\((\d+)\)", backend)
        if string:
            return sa.String(int(string[1]))
        if logical in {"str", "string", "text", "object"}:
            if backend in {"text", "ntext", "nvarchar(max)", "varchar(max)"} or logical == "text":
                return sa.UnicodeText()
            return sa.Unicode(255)
        if logical in {"uuid"}:
            return sa.Uuid()
        if logical in {"json", "jsonb"}:
            return sa.JSON()
        if logical in {"bool", "boolean"}:
            return sa.Boolean()
        if logical in {"date", "datetime.date"}:
            return sa.Date()
        if logical in {
            "datetime",
            "datetime.datetime",
            "datetime64[ns, utc]",
            "timestamp with time zone",
        }:
            return sa.DateTime(timezone=True)
        if logical in {"int", "int64", "uint32", "category"}:
            return sa.BigInteger()
        if logical in {"int32", "uint16"}:
            return sa.Integer()
        if logical in {"int8", "int16", "uint8"}:
            return sa.SmallInteger()
        if logical in {"uint64"}:
            return sa.Numeric(20, 0)
        if logical in {"float", "float32", "float64", "double", "real"}:
            return sa.Float(53)
        if logical in {"decimal", "numeric"}:
            numeric = re.fullmatch(r"(?:decimal|numeric)\((\d+),\s*(\d+)\)", backend)
            if numeric:
                precision, scale = map(int, numeric.groups())
                if not 1 <= precision <= 38 or not 0 <= scale <= precision:
                    raise PhysicalTableError("unsupported_numeric_precision")
                return sa.Numeric(precision, scale)
            return sa.Numeric(32, 18)
        raise PhysicalTableError("unsupported_column_type")

    def on_delete(self, value):
        if value.lower() not in {"restrict", "no action", "cascade", "set null", "set default"}:
            raise PhysicalTableError("unsupported_on_delete")
        return value.upper()


class MySQLCatalog(HostedCatalog):
    transactional_ddl = False

    def index_definitions(self, inspector, table):
        definitions = {}
        rows = inspector.bind.execute(
            sa.text(
                "SELECT INDEX_NAME, COLUMN_NAME, EXPRESSION, NON_UNIQUE FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=:table ORDER BY INDEX_NAME, SEQ_IN_INDEX"
            ),
            {"table": table},
        ).all()
        for name, column, expression, non_unique in rows:
            item = definitions.setdefault(
                name, dict(unique=not non_unique, column_names=[], expressions=[])
            )
            item["column_names"].append(column)
            item["expressions"].append(expression)
        return definitions

    def validate_index(self, expected, actual):
        expressions = {
            "uq_source_default": "CASE WHEN is_default = 1 THEN 1 ELSE NULL END",
            "uq_source_runtime": "CASE WHEN is_runtime = 1 THEN 1 ELSE NULL END",
            "uq_metatable_identifier": "NULLIF(identifier, '')",
        }
        if expected.name not in expressions:
            return super().validate_index(expected, actual)

        def normalize(value):
            return re.sub(r"[\s`()]|_utf8mb4", "", (value or "").replace("\\'", "'")).lower()

        if not actual["unique"] or [normalize(v) for v in actual["expressions"]] != [
            normalize(expressions[expected.name])
        ]:
            raise CatalogConfigurationError("catalog_index_definition_drift")

    @contextmanager
    def migration_guard(self, connection):
        from sqlalchemy.orm import Session

        # Hold catalog admission while implicit DDL commits use a separate connection.
        with Session(connection.engine) as session:
            yield session

    @contextmanager
    def migration_connection(self, engine):
        # DDL implicitly commits on MySQL. The shared bootstrap journal records
        # each acknowledged step on this dedicated autocommit connection.
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            yield connection

    default_schema = None
    uuid_default = "(replace(uuid(),'-',''))"

    def column_type(self, column):
        value = super().column_type(column)
        return mysql.DATETIME(fsp=6) if isinstance(value, sa.DateTime) else value

    def datetime_value(self, value):
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def validate_configuration(self, configuration):
        if configuration.default_schema != configuration.database_name:
            raise CatalogConfigurationError("MySQL uses the selected database as its schema.")

    def schema(self, name):
        return None if name in (None, "", "public") else name

    def physical_schema(self, source, schema):
        result = source.connection.database_name
        if schema not in (None, "", "public", result):
            raise PhysicalTableError("physical_schema_outside_runtime")
        return result

    def open_engine(self, source, resources, *, create=False, workspace=None):
        from api.backend.backends.adapters.postgresql_connection import _tls_file

        settings = source.connection
        tls = None
        if settings.ssl_mode != "disable":
            tls = ssl.create_default_context(cadata=settings.tls_ca_certificate)
            tls.check_hostname = settings.ssl_mode == "verify-full"
            tls.verify_mode = (
                ssl.CERT_REQUIRED
                if settings.ssl_mode in {"verify-ca", "verify-full"}
                else ssl.CERT_NONE
            )
            if settings.tls_client_certificate:
                tls.load_cert_chain(
                    _tls_file(resources, settings.tls_client_certificate),
                    _tls_file(resources, settings.tls_client_key),
                )
        url = sa.URL.create(
            "mysql+pymysql",
            username=settings.database_user,
            password=settings.password,
            host=settings.host,
            port=settings.port,
            database=settings.database_name,
            query={"charset": settings.default_charset or "utf8mb4"},
        )
        engine = sa.create_engine(
            url,
            pool_pre_ping=True,
            connect_args={
                "connect_timeout": 10,
                "read_timeout": 60,
                "write_timeout": 60,
                "ssl": tls,
                "ssl_disabled": tls is None,
            },
            execution_options={"schema_translate_map": {"public": None}},
        )

        @sa.event.listens_for(engine, "connect")
        def configure(connection, record):
            with connection.cursor() as cursor:
                if tls is not None:
                    cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
                    cipher = cursor.fetchone()
                    if not cipher or not cipher[1]:
                        raise CatalogConfigurationError("mysql_tls_required")
                cursor.execute("SET time_zone = '+00:00'")
                cursor.execute("SET SESSION innodb_lock_wait_timeout = 30")

        return engine

    def create_engine(self, url, *, native_values=False):
        return sa.create_engine(
            url, pool_pre_ping=True, isolation_level="READ COMMITTED", execution_options={"schema_translate_map": {"public": None}}
        )

    def _lock_timeout(self, session):
        import math

        from metatables.transfer_contract import remaining_seconds
        session.execute(sa.text(f"SET SESSION innodb_lock_wait_timeout = {max(1, math.ceil(remaining_seconds()))}"))

    def lock(self, session):
        self._lock_timeout(session)
        session.execute(sa.text("SELECT id FROM sql_security_state WHERE id=1 FOR UPDATE")).all()

    def lock_shared(self, session, *, write=False):
        self._lock_timeout(session)
        session.execute(sa.text("SELECT id FROM sql_security_state WHERE id=1 LOCK IN SHARE MODE")).all()

    @contextmanager
    def bootstrap_lock(self, engine):
        with engine.connect() as connection:
            if (
                connection.execute(
                    sa.text("SELECT GET_LOCK(CONCAT(DATABASE(), ':metatables:bootstrap'), 30)")
                ).scalar()
                != 1
            ):
                raise CatalogConfigurationError("bootstrap_lock_unavailable")
            try:
                yield
            finally:
                connection.execute(
                    sa.text("SELECT RELEASE_LOCK(CONCAT(DATABASE(), ':metatables:bootstrap'))")
                )

    def column_type_matches(self, expected, actual, dialect):
        if isinstance(expected, sa.Boolean):
            return isinstance(actual, mysql.TINYINT) and actual.display_width == 1
        return super().column_type_matches(expected, actual, dialect)

    def index_names(self, inspector, table):
        return set(
            inspector.bind.execute(
                sa.text(
                    "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=:table"
                ),
                {"table": table},
            ).scalars()
        )

    def schema_object_state(self, connection, name):
        if not sa.inspect(connection).has_table(name):
            return None
        quoted = connection.dialect.identifier_preparer.quote(name)
        return connection.exec_driver_sql(f"SHOW CREATE TABLE {quoted}").one()[1]

    def ensure_schema(self, connection, schema):
        if schema != connection.engine.url.database:
            raise PhysicalTableError("physical_schema_outside_runtime")

    def configure_operation(self, connection, *, write, timeout=15000):
        from metatables.transfer_contract import remaining_seconds
        timeout = min(timeout, max(1, int(remaining_seconds() * 1000)))
        connection.exec_driver_sql(f"SET SESSION MAX_EXECUTION_TIME = {int(timeout)}")

    def lock_table(self, connection, table):
        # Session lock lives until this owned connection is closed after commit.
        key = sha256(f"{table.schema}.{table.name}".encode()).hexdigest()
        if connection.execute(sa.text("SELECT GET_LOCK(:key, 30)"), {"key": key}).scalar() != 1:
            raise SQLExecutionError(code="physical_write_lock_unavailable")

    def validate_relations(self, connection, relations, writable):
        database = connection.engine.url.database
        for schema, table in relations:
            schema = database if schema in (None, "", "public") else schema
            if schema != database:
                raise SQLExecutionError(code="sql_scope_denied")
            kind = connection.execute(
                sa.text(
                    "SELECT TABLE_TYPE FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA=:schema AND TABLE_NAME=:table"
                ),
                {"schema": schema, "table": table},
            ).scalar()
            if kind != "BASE TABLE":
                raise SQLExecutionError(code="indirect_sql_relation_unsupported")
            if (schema, table) in writable or ("public", table) in writable:
                # TRIGGER visibility is privilege-dependent in MySQL. An empty
                # metadata result is proof only with an explicit disclosure grant.
                grants = [row[0] for row in connection.exec_driver_sql("SHOW GRANTS").all()]
                allowed = {"*.*", f"`{database}`.*", f"`{database}`.`{table}`"}
                visible = False
                for grant in grants:
                    match = re.match(r"GRANT (.+?) ON (.+?) TO ", grant, re.I)
                    if (
                        match
                        and match[2] in allowed
                        and any(
                            value.strip() in {"ALL PRIVILEGES", "TRIGGER"}
                            for value in match[1].split(",")
                        )
                    ):
                        visible = True
                if not visible:
                    raise SQLExecutionError(code="physical_scope_introspection_unavailable")
                trigger = connection.execute(
                    sa.text(
                        "SELECT COUNT(*) FROM information_schema.TRIGGERS "
                        "WHERE EVENT_OBJECT_SCHEMA=:schema AND EVENT_OBJECT_TABLE=:table"
                    ),
                    {"schema": schema, "table": table},
                ).scalar()
                if trigger:
                    raise SQLExecutionError(code="triggered_sql_write_unsupported")
                affected = connection.execute(
                    sa.text(
                        "SELECT CONSTRAINT_SCHEMA, TABLE_NAME "
                        "FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE UNIQUE_CONSTRAINT_SCHEMA=:schema "
                        "AND REFERENCED_TABLE_NAME=:table AND (DELETE_RULE IN ('CASCADE','SET NULL') "
                        "OR UPDATE_RULE IN ('CASCADE','SET NULL'))"
                    ),
                    {"schema": schema, "table": table},
                ).all()
                if any((s, n) not in writable for s, n in affected):
                    raise SQLExecutionError(code="unscoped_cascade_denied")


class MSSQLCatalog(HostedCatalog):
    def index_predicate(self, expected, dialect):
        return {
            "uq_source_default": "is_default = 1",
            "uq_source_runtime": "is_runtime = 1",
            "uq_metatable_identifier": "identifier IS NOT NULL AND identifier <> ''",
            "ix_update_run_admission": "admission_uid IS NOT NULL",
            "uq_metatable_fk_name": "name IS NOT NULL",
            "uq_metatable_index_name": "name IS NOT NULL",
        }.get(expected.name)

    def check_constraints(self, inspector, table):
        return [
            dict(row)
            for row in inspector.bind.execute(
                sa.text(
                    "SELECT c.name, c.definition AS sqltext FROM sys.check_constraints c "
                    "JOIN sys.tables t ON t.object_id=c.parent_object_id "
                    "JOIN sys.schemas s ON s.schema_id=t.schema_id "
                    "WHERE s.name='dbo' AND t.name=:table AND c.is_disabled=0 AND c.is_not_trusted=0"
                ),
                {"table": table},
            ).mappings()
        ]

    def column_type_matches(self, expected, actual, dialect):
        if isinstance(expected, sa.JSON):
            return isinstance(actual, mssql.NVARCHAR) and actual.length is None
        return super().column_type_matches(expected, actual, dialect)

    def unique_constraints(self, inspector, table, schema=None):
        return [
            dict(name=item["name"], column_names=item["column_names"])
            for item in inspector.get_indexes(table, schema=schema)
            if item["unique"]
        ]

    def column_type(self, column):
        value = super().column_type(column)
        if isinstance(value, sa.Text):
            return sa.UnicodeText()
        if isinstance(value, sa.String):
            return sa.Unicode(value.length)
        return value

    default_schema = "dbo"
    uuid_default = "newid()"

    def schema(self, name):
        return "dbo" if name in (None, "", "public") else name

    def physical_schema(self, source, schema):
        return source.connection.default_schema if schema in (None, "", "public") else schema

    def on_delete(self, value):
        return "NO ACTION" if value.lower() == "restrict" else super().on_delete(value)

    def open_engine(self, source, resources, *, create=False, workspace=None):
        settings = source.connection
        url = sa.URL.create(
            "mssql+pyodbc",
            username=settings.database_user,
            password=settings.password,
            host=settings.host,
            port=settings.port,
            database=settings.database_name,
            query={
                "driver": "ODBC Driver 18 for SQL Server",
                "Encrypt": "yes" if settings.encrypt else "no",
                "TrustServerCertificate": "yes" if settings.trust_server_certificate else "no",
            },
        )
        return self.create_engine(url)

    def create_engine(self, url, *, native_values=False):
        return sa.create_engine(
            url,
            pool_pre_ping=True,
            connect_args={"timeout": 10},
            execution_options={"schema_translate_map": {"public": "dbo"}},
        )

    def _lock_timeout(self, session):
        from metatables.transfer_contract import remaining_seconds
        session.execute(sa.text(f"SET LOCK_TIMEOUT {max(1, int(remaining_seconds() * 1000))}"))

    def lock(self, session):
        self._lock_timeout(session)
        session.execute(sa.text("SELECT id FROM sql_security_state WITH (XLOCK, HOLDLOCK) WHERE id=1")).all()

    def lock_shared(self, session, *, write=False):
        self._lock_timeout(session)
        session.execute(sa.text("SELECT id FROM sql_security_state WITH (HOLDLOCK) WHERE id=1")).all()

    @contextmanager
    def bootstrap_lock(self, engine):
        with engine.connect() as connection:
            result = connection.exec_driver_sql(
                "DECLARE @result int; EXEC @result = sp_getapplock "
                "@Resource='metatables:bootstrap', @LockMode='Exclusive', @LockOwner='Session', "
                "@LockTimeout=30000; SELECT @result;"
            ).scalar()
            if result is None or result < 0:
                raise CatalogConfigurationError("bootstrap_lock_unavailable")
            try:
                yield
            finally:
                connection.exec_driver_sql(
                    "EXEC sp_releaseapplock @Resource='metatables:bootstrap', @LockOwner='Session'"
                )

    def ensure_schema(self, connection, schema):
        if schema not in sa.inspect(connection).get_schema_names():
            from sqlalchemy.schema import CreateSchema

            connection.execute(CreateSchema(schema))

    def configure_operation(self, connection, *, write, timeout=15000):
        from metatables.transfer_contract import remaining_seconds
        timeout = min(timeout, max(1, int(remaining_seconds() * 1000)))
        connection.exec_driver_sql(f"SET LOCK_TIMEOUT {int(timeout)}")
        connection.connection.driver_connection.timeout = max(1, (timeout + 999) // 1000)

    def lock_table(self, connection, table):
        key = "metatables:table:" + sha256(f"{table.schema}.{table.name}".encode()).hexdigest()
        result = connection.execute(
            sa.text(
                "DECLARE @result int; EXEC @result = sp_getapplock @Resource=:key, "
                "@LockMode='Exclusive', @LockOwner='Transaction', @LockTimeout=30000; SELECT @result"
            ),
            {"key": key},
        ).scalar()
        if result is None or result < 0:
            raise SQLExecutionError(code="physical_write_lock_unavailable")

    def validate_relations(self, connection, relations, writable):
        visibility = connection.exec_driver_sql(
            "SELECT HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'VIEW DEFINITION')"
        ).scalar()
        if visibility != 1:
            raise SQLExecutionError(code="physical_scope_introspection_unavailable")
        for schema, table in relations:
            schema = self.schema(schema)
            row = connection.execute(
                sa.text(
                    "SELECT o.object_id, o.type FROM sys.objects o "
                    "JOIN sys.schemas s ON s.schema_id=o.schema_id WHERE s.name=:schema AND o.name=:table"
                ),
                {"schema": schema, "table": table},
            ).first()
            if row is None or row.type.strip() != "U":
                raise SQLExecutionError(code="indirect_sql_relation_unsupported")
            if (schema, table) in writable or ("public", table) in writable:
                if connection.execute(
                    sa.text(
                        "SELECT COUNT(*) FROM sys.triggers WHERE parent_id=:uid AND is_disabled=0"
                    ),
                    {"uid": row.object_id},
                ).scalar():
                    raise SQLExecutionError(code="triggered_sql_write_unsupported")
                affected = connection.execute(
                    sa.text(
                        "SELECT s.name, t.name FROM sys.foreign_keys f "
                        "JOIN sys.tables t ON t.object_id=f.parent_object_id JOIN sys.schemas s ON s.schema_id=t.schema_id "
                        "WHERE f.referenced_object_id=:uid AND (f.delete_referential_action>0 OR f.update_referential_action>0)"
                    ),
                    {"uid": row.object_id},
                ).all()
                if any(
                    (s, n) not in writable and ("public", n) not in writable for s, n in affected
                ):
                    raise SQLExecutionError(code="unscoped_cascade_denied")
