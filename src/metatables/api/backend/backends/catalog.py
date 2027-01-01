"""Catalog connection, lock and migration mechanics for bound backends."""

import logging
import threading
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import URL

from metatables.api.backend.backends import catalog_ddl  # register reserved-schema renderers
from metatables.api.backend.backends.contracts import CatalogConfigurationError
from metatables.api.request_timing import catalog_lock_wait

logger = logging.getLogger(__name__)

# The lock's connection is otherwise idle for the whole bootstrap; a tunnel or NAT
# drops idle TCP connections, and with the connection the server drops the lock.
BOOTSTRAP_LOCK_HEARTBEAT_SECONDS = 30


# The seconds since the server received the batch this ends (MetaTables #207). In a batch
# that takes the catalog lock that is the wait for it, without the round trip:
# statement_timestamp() is the same for every statement of one message.
POSTGRESQL_BATCH_SECONDS = "EXTRACT(EPOCH FROM clock_timestamp() - statement_timestamp())"


class BootstrapLockLost(RuntimeError):
    """The bootstrap lock's connection, and so the lock, was lost before a commit."""


class HeldLock:
    """A session lock held on its own connection for a whole bootstrap (MetaTables #65).

    A heartbeat keeps the connection in use so it is not dropped as idle.
    ``check()`` fails before a commit if the connection was lost anyway. At
    release a lost connection means the server already released the lock: a
    warning, never a failure of work that committed.
    """

    def __init__(self, connection=None, release_sql=None, *, interval=BOOTSTRAP_LOCK_HEARTBEAT_SECONDS):
        self.connection, self.release_sql, self.lost = connection, release_sql, None
        self._stop, self._use = threading.Event(), threading.Lock()
        self._heartbeat = None
        if connection is not None:
            self._heartbeat = threading.Thread(target=self._beat, args=(interval,), daemon=True,
                                               name="metatables-bootstrap-lock")
            self._heartbeat.start()

    def _beat(self, interval):
        while not self._stop.wait(interval):
            with self._use:
                try:
                    self.connection.exec_driver_sql("SELECT 1")
                except Exception as exc:
                    self.lost = exc
                    return

    def check(self):
        if self.lost is not None:
            raise BootstrapLockLost("The bootstrap lock's connection was lost before commit; "
                                    "nothing was committed. Retry the migration.") from self.lost

    def release(self):
        if self.connection is None:
            return
        self._stop.set()
        self._heartbeat.join()
        try:
            with self._use:
                self.connection.exec_driver_sql(self.release_sql)
        except Exception:
            logger.warning("The bootstrap lock's connection was lost; the server released the lock with it.",
                           exc_info=True)


class PostgreSQLCatalog:
    default_schema = "public"
    transactional_ddl = True
    # Whether a namespace is a schema here, or only part of a table's name (ADR 0042).
    namespaces_are_schemas = True
    schema_case_sensitive = True

    def container_exists(self, connection, name):
        return bool(connection.execute(
            text("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = :name)"), {"name": name}).scalar())

    def create_container(self, connection, name):
        """A namespace's schema. ``mt_owner`` owns the tables, so it creates in it too."""
        connection.exec_driver_sql(f'CREATE SCHEMA "{name}"')
        connection.exec_driver_sql(f'GRANT USAGE, CREATE ON SCHEMA "{name}" TO "mt_owner"')

    def create_engine(self, url, *, native_values=False):
        engine = create_engine(url, pool_pre_ping=True, future=True)
        @event.listens_for(engine, "connect", insert=True)
        def catalog_search_path(connection, record):
            previous = connection.autocommit
            connection.autocommit = True
            with connection.cursor() as cursor:
                cursor.execute("SET search_path TO metatables")
            connection.autocommit = previous
        return engine

    def open_engine(self, source, resources, *, create=False, workspace=None):
        from metatables.api.backend.backends.adapters.postgresql_connection import _tls_file

        settings = source.connection
        query = {"sslmode": settings.ssl_mode, "connect_timeout": "5"}
        for key, material in (
            ("sslrootcert", settings.tls_ca_certificate),
            ("sslcert", settings.tls_client_certificate),
            ("sslkey", settings.tls_client_key),
        ):
            value = _tls_file(resources, material)
            if value:
                query[key] = value
        return self.create_engine(
            URL.create(
                "postgresql+psycopg2",
                username=settings.database_user,
                password=settings.password,
                host=settings.host,
                port=settings.port,
                database=settings.database_name,
                query=query,
            )
        )

    def open_reader(self, source, resources):
        return self.open_engine(source, resources)

    def validate_configuration(self, configuration):
        if configuration.default_schema != self.default_schema:
            raise ValueError(f"The runtime DataSource requires the {self.default_schema} schema.")

    def _lock_timeout(self, session):
        from metatables.contracts.transfer import remaining_seconds
        milliseconds = max(1, int(remaining_seconds() * 1000))
        session.execute(text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": str(milliseconds)})

    def lock(self, session):
        self._take_lock(session, "FOR UPDATE", exclusive=session)

    def lock_shared(self, session, *, write=False):
        self._take_lock(session, "FOR SHARE")

    def _take_lock(self, session, mode, *, exclusive=None):
        self._lock_timeout(session)
        with catalog_lock_wait(exclusive=exclusive) as wait:
            wait.server_seconds = session.execute(text(
                f"SELECT id FROM metatables.sql_security_state WHERE id=1 {mode}; "
                f"SELECT {POSTGRESQL_BATCH_SECONDS}"
            )).scalar()

    def initialize_namespace(self, connection):
        if connection.exec_driver_sql("SELECT to_regclass('public.metatables_catalog_version')").scalar():
            raise CatalogConfigurationError("Earlier development catalogs must be recreated through Settings.")
        if not connection.exec_driver_sql("SELECT to_regnamespace('metatables')").scalar():
            connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS metatables")

    def unique_constraints(self, inspector, table, schema=None):
        return inspector.get_unique_constraints(table, schema=schema)

    def check_constraints(self, inspector, table):
        return inspector.get_check_constraints(table)

    def index_names(self, inspector, table):
        return {item["name"] for item in inspector.get_indexes(table)} | {
            item["name"] for item in self.unique_constraints(inspector, table)
        }

    def index_definitions(self, inspector, table):
        definitions = {item["name"]: item for item in inspector.get_indexes(table)}
        for item in self.unique_constraints(inspector, table):
            definitions.setdefault(item["name"], dict(item, unique=True))
        for item in definitions.values():
            item["dialect"] = inspector.bind.dialect.name
        return definitions

    def index_predicate(self, expected, dialect):
        return expected.dialect_options[dialect].get("where")

    def validate_index(self, expected, actual):
        from sqlalchemy import UniqueConstraint

        unique = True if isinstance(expected, UniqueConstraint) else bool(expected.unique)
        if bool(actual["unique"]) != unique or list(actual["column_names"]) != [
            c.name for c in expected.columns
        ]:
            raise CatalogConfigurationError("catalog_index_definition_drift")
        dialect = actual.get("dialect")
        if dialect is not None:
            import re

            def normalize(value):
                value = "" if value is None else str(value).lower()
                value = re.sub(r"::(?:text|character varying)", "", value)
                value = re.sub(r"\btrue\b", "1", value)
                return re.sub(r"[\s\[\]`\"()]|\bn(?=')", "", value)

            observed = actual.get("dialect_options", {}).get(f"{dialect}_where")
            if normalize(observed) != normalize(self.index_predicate(expected, dialect)):
                raise CatalogConfigurationError("catalog_index_predicate_drift")

    def column_type_matches(self, expected, actual, dialect):
        import re

        def normalize(value):
            return re.sub(r"\s+", "", str(value.compile(dialect=dialect)).lower())

        return normalize(expected) == normalize(actual)

    def schema_object_state(self, connection, name):
        from sqlalchemy import inspect

        inspector = inspect(connection)
        if not inspector.has_table(name):
            return None
        return {
            "columns": [
                {
                    k: str(v)
                    for k, v in column.items()
                    if k in {"name", "type", "nullable", "default"}
                }
                for column in inspector.get_columns(name)
            ],
            "pk": inspector.get_pk_constraint(name),
            "fk": inspector.get_foreign_keys(name),
            "indexes": inspector.get_indexes(name),
            "unique": self.unique_constraints(inspector, name),
            "checks": self.check_constraints(inspector, name),
        }

    def registration_schema(self, source, name):
        return name or source.connection.default_schema

    def external_schema(self, source, name):
        """The schema of a table MetaTables did not create, or a refusal."""
        return self.registration_schema(source, name)

    def schema(self, name):
        return name

    @contextmanager
    def bootstrap_lock(self, engine):
        with engine.connect() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout = '30s'")
            connection.exec_driver_sql("SELECT pg_advisory_lock(hashtext('metatables:bootstrap'))")
            lock = HeldLock(connection, "SELECT pg_advisory_unlock(hashtext('metatables:bootstrap'))")
            try:
                yield lock
            finally:
                lock.release()

    @contextmanager
    def migration_connection(self, engine):
        with engine.connect() as connection, connection.begin():
            yield connection


class SQLiteCatalog(PostgreSQLCatalog):
    default_schema = None
    namespaces_are_schemas = False

    def initialize_namespace(self, connection):
        pass

    def create_engine(self, url, *, native_values=False):
        options = {"timeout": 30, "check_same_thread": False}
        if native_values:
            import sqlite3

            from metatables.api.backend.backends.adapters.sqlite_connection import (
                register_converters,
            )

            register_converters()
            options["detect_types"] = sqlite3.PARSE_DECLTYPES
        engine = create_engine(url, pool_pre_ping=True, future=True, connect_args=options)
        if native_values:
            from metatables.api.backend.persistence.sqlite_types import install_native_result_types

            install_native_result_types(engine)

        @event.listens_for(engine, "connect")
        def configure(connection, record):
            connection.isolation_level = None
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=30000")
            connection.execute("PRAGMA journal_mode=WAL")

        @event.listens_for(engine, "begin")
        def begin(connection):
            connection.exec_driver_sql("BEGIN IMMEDIATE")

        return engine

    def open_reader(self, source, resources):
        return create_engine(
            URL.create("sqlite", database=str(source.connection.path)),
            connect_args={"check_same_thread": False, "timeout": 30},
        )

    def open_engine(self, source, resources, *, create=False, workspace=None):
        path = source.connection.path
        if not path.exists() and not create:
            if (path.parent / "catalog.sqlite").exists() or (
                path.parent / "tables.sqlite"
            ).exists():
                raise CatalogConfigurationError(
                    "An earlier development store exists. Use Destroy local database in Settings, then run MetaTables migrations."
                )
            return None
        if create and workspace is not None:
            from metatables.api.backend.integrations.local_workspace import _bind_file

            _bind_file(path, workspace_uid=workspace.uid, purpose="runtime")
        return self.create_engine(URL.create("sqlite", database=str(path)), native_values=True)

    @contextmanager
    def bootstrap_lock(self, engine):
        import fcntl
        import os
        import time

        path = Path(str(engine.url.database) + ".bootstrap.lock")
        with path.open("a") as stream:
            os.chmod(path, 0o600)
            deadline = time.monotonic() + 30
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise CatalogConfigurationError("bootstrap_lock_unavailable") from exc
                    time.sleep(0.05)
            # A local file lock cannot be dropped by the network.
            yield HeldLock()

    def lock_shared(self, session, *, write=False):
        # WAL readers do not block permission publication. Keep SQLite's native
        # writer guard for all admissions, including reads, to fence revocation.
        return self.lock(session)

    def lock(self, session):
        from metatables.contracts.transfer import remaining_seconds
        connection = session.connection()
        connection.exec_driver_sql(f"PRAGMA busy_timeout={max(1, int(remaining_seconds() * 1000))}")
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")

    def schema(self, name):
        return None

    @contextmanager
    def migration_connection(self, engine):
        with engine.connect() as connection:
            raw = connection.connection.driver_connection
            previous = raw.execute("PRAGMA foreign_keys").fetchone()[0]
            raw.execute("PRAGMA foreign_keys=OFF")
            try:
                with connection.begin():
                    if not raw.in_transaction:
                        connection.exec_driver_sql("BEGIN IMMEDIATE")
                    yield connection
                    if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
                        raise RuntimeError("Catalog migration would leave invalid references")
            finally:
                raw.execute(f"PRAGMA foreign_keys={int(previous)}")
