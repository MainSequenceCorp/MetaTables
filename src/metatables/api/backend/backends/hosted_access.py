"""MySQL and SQL Server native permissions behind the same access facet."""

import logging
import re
from contextlib import ExitStack, contextmanager
from dataclasses import replace

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from metatables.api.backend.backends.access import (
    DatabaseAccess,
    referential_action,
    retired_roles,
)
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.backends.mssql_cursor import CancellableCursor
from metatables.api.backend.backends.relation_tables import catalog_table
from metatables.api.backend.persistence.models import Base, SQLSecurityState
from metatables.api.request_timing import catalog_lock_wait, commit_time

logger = logging.getLogger(__name__)


# Every kind of MySQL object that runs as the account it names.
MYSQL_DEFINERS = " UNION ALL ".join(
    f"SELECT DEFINER FROM information_schema.{name}" for name in ("VIEWS", "ROUTINES", "TRIGGERS", "EVENTS"))


def mysql_identifier(value):
    return "`" + str(value).replace("`", "``") + "`"


def ms_identifier(value):
    return "[" + str(value).replace("]", "]]") + "]"


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


class HostedAccess(DatabaseAccess):
    def initialize(self, session, *, revisions=None):
        self.identity_secret()
        self.secure_defaults(session.connection())
        state = session.get(SQLSecurityState, 1)
        if state is None:
            state = SQLSecurityState(id=1, ready=True, pending=True, manifest={})
            session.add(state)
        state.ready = True
        session.flush()
        self.reconcile(session, inspect_objects=True)

    def secure_defaults(self, connection):
        raise NotImplementedError

    def reconcile(self, session, *, inspect_objects=False):
        if inspect_objects:
            self.secure_defaults(session.connection())
        return super().reconcile(session, inspect_objects=inspect_objects)

    def validate_table(self, connection, table):
        schema = self.backend.catalog.registration_schema(self.source, table.physical_schema)
        if catalog_table(schema, table.physical_table_name, self.source.connection.default_schema):
            raise SQLExecutionError(code="catalog_table_registration_denied")
        import sqlalchemy as sa
        if table.physical_table_name in sa.inspect(connection).get_view_names(schema=schema):
            if table.table_contract.get("physical", {}).get("relation_kind", "table") != "view":
                raise SQLExecutionError(code="relation_kind_mismatch")
            self.backend.tables.relations.validate_runtime_view(connection, schema, table.physical_table_name)
            return False
        # Existing adapter inspection runs once here, never during caller SQL.
        try:
            self.backend.catalog.validate_relations(
                connection,
                {(schema, table.physical_table_name)},
                {(schema, table.physical_table_name)},
            )
        except SQLExecutionError as exc:
            if exc.code == "triggered_sql_write_unsupported":
                return False
            raise
        return True

    def caller_settings(self, identity):
        return replace(self.source.connection, database_user=identity.role, password=identity.password)

    @contextmanager
    def connection(self, identity, *, write, timeout):
        source = replace(self.source, connection=self.caller_settings(identity))
        from metatables.api.backend.backends.connection_pool import pooled_engine

        # Neither driver can reset a session, so caller SQL runs on a connection that
        # closes afterwards; it still counts against the server's cap (ADR 0022).
        engine = pooled_engine(source, self.backend.catalog, reuse=False)
        raw = engine.raw_connection()
        try:
            self.configure(raw, write=write, timeout=timeout)
            yield raw
            if raw.is_valid is False and not write:
                return
            try:
                commit_time(raw.commit)()
            except Exception as exc:
                raise SQLExecutionError(
                    code="sql_write_outcome_unknown"
                    if write
                    else "compiled_sql_database_error"
                ) from exc
        except BaseException:
            if raw.is_valid:
                raw.rollback()
            raise
        finally:
            raw.close()


class MySQLAccess(HostedAccess):
    def prerequisite_problems(self, connection):
        """A namespace is a database (ADR 0042): the login creates them and grants access to them."""
        login = connection.exec_driver_sql("SELECT CURRENT_USER()").scalar()
        creates = grants = False
        # Without a user it lists what the session's roles give, too.
        for (grant,) in connection.exec_driver_sql("SHOW GRANTS").all():
            match = re.match(r"GRANT (.+?) ON (.+?) TO .+?( WITH GRANT OPTION)?$", grant, re.I)
            if match is None or match[2] not in {"*.*", "`%`.*"}:
                continue
            creates |= bool({"ALL PRIVILEGES", "CREATE"} & {name.strip().upper() for name in match[1].split(",")})
            grants |= match[3] is not None
        return ([] if creates else [f"{login} cannot create databases (CREATE on *.*)"]) + (
            [] if grants else [f"{login} cannot grant access to the databases it creates (GRANT OPTION on *.*)"])

    def caller_settings(self, identity):
        """MySQL refuses a login that selects a database it has no table in. A caller whose
        tables are all in namespaces has none there, so none is selected."""
        settings = super().caller_settings(identity)
        default = {None, "", "public", settings.database_name}
        if any(schema in default for schema, _table in identity.readable or ()):
            return settings
        return replace(settings, database_name=None)

    def result_cursor(self, connection):
        from pymysql.cursors import SSCursor
        return connection.cursor(SSCursor)

    def close_result(self, connection, cursor, *, incomplete=False):
        if incomplete:
            try:
                self.cancel(connection, cursor)
            finally:
                # SSCursor.close() otherwise drains every remaining row.
                connection.invalidate()
                cursor._result = None
        cursor.close()

    def secure_defaults(self, connection):
        # Mandatory roles are outside this application's graph and cannot be
        # disabled by a caller session. Refuse that configuration explicitly.
        if connection.exec_driver_sql("SELECT @@mandatory_roles").scalar():
            raise SQLExecutionError(code="mysql_mandatory_roles_unsupported")

    def cascade_targets(self, connection, table):
        schema = self.backend.catalog.registration_schema(self.source, table.physical_schema)
        rows = connection.execute(
            text(
                "SELECT CONSTRAINT_SCHEMA, TABLE_NAME, DELETE_RULE, UPDATE_RULE FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE UNIQUE_CONSTRAINT_SCHEMA=:schema AND REFERENCED_TABLE_NAME=:name AND (DELETE_RULE NOT IN ('RESTRICT','NO ACTION') OR UPDATE_RULE NOT IN ('RESTRICT','NO ACTION'))"
            ),
            {"schema": schema, "name": table.physical_table_name},
        )
        return {(schema, name, referential_action(delete), referential_action(update)) for schema, name, delete, update in rows}

    def reconcile(self, session, *, inspect_objects=False):
        state = session.get(SQLSecurityState, 1)
        if state is None or not state.ready:
            raise SQLExecutionError(code="sql_security_not_initialized")
        if inspect_objects:
            self.secure_defaults(session.connection())
            self.refresh_policies(session)
        desired = self.plan(session)
        previous = state.manifest
        desired["retired_roles"] = retired_roles(previous, desired)
        state.manifest, state.pending = desired, True
        session.info["sql_deferred_access"] = self
        session.flush()

    def finish_pending(self, engine):
        # GRANT commits implicitly. Publish the catalog intent first, and keep
        # caller admission closed until the independently committed ACL matches.
        with Session(engine) as session:
            with catalog_lock_wait(exclusive=session):
                state = session.scalar(
                    select(SQLSecurityState).where(SQLSecurityState.id == 1).with_for_update()
                )
            if state is None or not state.ready:
                raise SQLExecutionError(code="sql_security_not_initialized")
            if state.pending:
                self.apply(session, state.manifest, {})
                state.pending = False
                session.commit()

    def apply(self, session, desired, previous, *, full=True):
        q = mysql_identifier
        with ExitStack() as resources:
            engine = self.backend.catalog.open_engine(self.source, resources)
            engine.hide_parameters = True
            try:
                with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                    roles = desired["roles"]
                    for name, definition in roles.items():
                        account = f"{q(name)}@'%'"
                        if definition["login"]:
                            connection.execute(
                                text(
                                    f"CREATE USER IF NOT EXISTS {account} IDENTIFIED BY :password"
                                ),
                                {"password": self.password(name)},
                            )
                            connection.execute(
                                text(
                                    f"ALTER USER {account} IDENTIFIED BY :password WITH MAX_USER_CONNECTIONS 8"
                                ),
                                {"password": self.password(name)},
                            )
                        else:
                            connection.exec_driver_sql(
                                f"CREATE ROLE IF NOT EXISTS {account}",
                                execution_options={"no_parameters": True},
                            )
                    for name in desired.get("retired_roles", ()):
                        # REVOKE fails on an account that is gone, which would keep admission
                        # closed. One the check dropped but could not record is empty again
                        # here, and the next check drops it.
                        connection.exec_driver_sql(
                            f"CREATE ROLE IF NOT EXISTS {q(name)}@'%'",
                            execution_options={"no_parameters": True},
                        )
                    for name in set(roles) | set(desired.get("retired_roles", ())):
                        account = f"{q(name)}@'%'"
                        connection.exec_driver_sql(
                            f"REVOKE ALL PRIVILEGES, GRANT OPTION FROM {account}",
                            execution_options={"no_parameters": True},
                        )
                        parents = connection.execute(
                            text(
                                "SELECT FROM_USER, FROM_HOST FROM mysql.role_edges WHERE TO_USER=:name AND TO_HOST='%'"
                            ),
                            {"name": name},
                        ).all()
                        for parent, host in parents:
                            connection.exec_driver_sql(
                                f"REVOKE {q(parent)}@{literal(host)} FROM {account}",
                                execution_options={"no_parameters": True},
                            )
                    for member, parent in desired["memberships"]:
                        connection.exec_driver_sql(
                            f"GRANT {q(parent)}@'%' TO {q(member)}@'%'",
                            execution_options={"no_parameters": True},
                        )
                    for name, schema, table, write in desired["privileges"]:
                        permissions = "SELECT, INSERT, UPDATE, DELETE" if write else "SELECT"
                        connection.exec_driver_sql(
                            f"GRANT {permissions} ON {q(schema)}.{q(table)} TO {q(name)}@'%'",
                            execution_options={"no_parameters": True},
                        )
                    for name, definition in roles.items():
                        if definition["login"]:
                            connection.exec_driver_sql(
                                f"SET DEFAULT ROLE ALL TO {q(name)}@'%'",
                                execution_options={"no_parameters": True},
                            )
            finally:
                engine.dispose()

    def drop_roles(self, connection, names):
        # DROP USER commits implicitly, so it runs apart from the catalog's transaction, as
        # grants do. MySQL refuses to drop the definer of a view, trigger, routine or event,
        # but only warns a login that may leave one without its definer: look for them first.
        q, dropped, kept = mysql_identifier, [], []
        with ExitStack() as resources:
            engine = self.backend.catalog.open_engine(self.source, resources)
            try:
                with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
                    definers = set(admin.exec_driver_sql(MYSQL_DEFINERS).scalars())
                    for name in names:
                        if f"{name}@%" in definers:
                            kept.append(name)
                            continue
                        try:
                            admin.exec_driver_sql(f"DROP USER IF EXISTS {q(name)}@'%'",
                                                  execution_options={"no_parameters": True})
                            # An account that was not there leaves note 3162; listing accounts
                            # would need a privilege this login may lack.
                            if all(code != 3162 for _, code, _ in admin.exec_driver_sql("SHOW WARNINGS").all()):
                                dropped.append(name)
                        except DBAPIError:
                            logger.warning("Role %s could not be dropped", name, exc_info=True)
                            kept.append(name)
            finally:
                engine.dispose()
        return dropped, kept

    def configure(self, raw, *, write, timeout):
        with raw.cursor() as cursor:
            cursor.execute("SET ROLE ALL")
            cursor.execute(
                "START TRANSACTION READ WRITE" if write else "START TRANSACTION READ ONLY"
            )

    def submit(self, cursor, statement, parameters):
        # PyMySQL never enables CLIENT.MULTI_STATEMENTS for these connections.
        cursor.execute(statement, parameters or None)

    def cancel(self, connection, cursor):
        # KILL QUERY requires a separate administrative connection; closing a
        # client socket alone does not stop a running MySQL statement.
        with ExitStack() as resources:
            engine = self.backend.catalog.open_engine(self.source, resources)
            try:
                with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
                    admin.exec_driver_sql(
                        f"KILL QUERY {int(connection.driver_connection.thread_id())}"
                    )
            finally:
                engine.dispose()


class MSSQLAccess(HostedAccess):
    def prerequisite_problems(self, connection):
        login, database, creates_schemas = connection.exec_driver_sql(
            "SELECT SUSER_SNAME(), DB_NAME(), HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'CREATE SCHEMA')").one()
        return [] if creates_schemas else [f'{login} cannot create schemas in database "{database}"']

    def result_cursor(self, connection):
        return CancellableCursor(connection.cursor())

    def complete(self, cursor):
        # Surface failures in later statements of a SQL Server batch before
        # committing. Advancing result sets discards their rows without fetching.
        while cursor.nextset():
            pass

    def secure_defaults(self, connection):
        q = ms_identifier
        rows = connection.exec_driver_sql(
            "SELECT p.permission_name, p.class, OBJECT_SCHEMA_NAME(p.major_id), OBJECT_NAME(p.major_id), COL_NAME(p.major_id,p.minor_id), SCHEMA_NAME(p.major_id) FROM sys.database_permissions p LEFT JOIN sys.objects o ON o.object_id=p.major_id AND p.class=1 WHERE p.grantee_principal_id=DATABASE_PRINCIPAL_ID('public') AND p.state IN ('G','W') AND (p.class=0 AND p.permission_name<>'CONNECT' OR p.class=3 AND SCHEMA_NAME(p.major_id) NOT IN ('sys','INFORMATION_SCHEMA') OR p.class=1 AND o.is_ms_shipped=0)"
        ).all()
        for permission, kind, schema, table, column, schema_target in rows:
            target = (
                f" ON OBJECT::{q(schema)}.{q(table)}"
                if kind == 1
                else f" ON SCHEMA::{q(schema_target)}"
                if kind == 3
                else ""
            )
            columns = f" ({q(column)})" if column else ""
            connection.exec_driver_sql(f"REVOKE {permission}{target}{columns} FROM public CASCADE")

    def cascade_targets(self, connection, table):
        schema = self.backend.catalog.registration_schema(self.source, table.physical_schema)
        target = ms_identifier(schema) + "." + ms_identifier(table.physical_table_name)
        rows = connection.execute(
            text(
                "SELECT OBJECT_SCHEMA_NAME(parent_object_id), OBJECT_NAME(parent_object_id), delete_referential_action_desc, update_referential_action_desc FROM sys.foreign_keys WHERE referenced_object_id=OBJECT_ID(:target) AND (delete_referential_action<>0 OR update_referential_action<>0)"
            ),
            {"target": target},
        )
        return {(schema, name, referential_action(delete), referential_action(update)) for schema, name, delete, update in rows}

    def apply(self, session, desired, previous, *, full=True):
        connection = session.connection()
        connection.engine.hide_parameters = True
        q = ms_identifier
        for name, definition in desired["roles"].items():
            if definition["login"]:
                # Bind secret material instead of embedding it in diagnostics.
                prefix = (
                    f"IF SUSER_ID({literal(name)}) IS NULL CREATE LOGIN {q(name)} WITH PASSWORD="
                )
                for start, end in (
                    (prefix, ", CHECK_POLICY=OFF"),
                    (f"ALTER LOGIN {q(name)} WITH PASSWORD=", ""),
                ):
                    connection.execute(
                        text(
                            "DECLARE @command nvarchar(max) = :start + QUOTENAME(:password, CHAR(39)) + :end; EXEC(@command)"
                        ),
                        {"start": start, "password": self.password(name), "end": end},
                        execution_options={"hide_parameters": True},
                    )
                elevated = connection.execute(
                    text(
                        "SELECT 1 FROM sys.server_role_members WHERE member_principal_id=SUSER_ID(:name) UNION ALL SELECT 1 FROM sys.server_permissions WHERE grantee_principal_id=SUSER_ID(:name) AND permission_name<>'CONNECT SQL'"
                    ),
                    {"name": name},
                ).first()
                if elevated:
                    raise SQLExecutionError(code="sql_principal_permission_drift")
                connection.exec_driver_sql(
                    f"IF USER_ID({literal(name)}) IS NULL CREATE USER {q(name)} FOR LOGIN {q(name)}"
                )
            else:
                connection.exec_driver_sql(
                    f"IF DATABASE_PRINCIPAL_ID({literal(name)}) IS NULL CREATE ROLE {q(name)} AUTHORIZATION dbo"
                )
        names = set(desired["roles"]) | set(previous.get("roles", {}))
        for name in names:
            owned = connection.execute(
                text(
                    "SELECT 1 FROM sys.schemas WHERE principal_id=DATABASE_PRINCIPAL_ID(:name) UNION ALL SELECT 1 FROM sys.objects WHERE principal_id=DATABASE_PRINCIPAL_ID(:name) UNION ALL SELECT 1 FROM sys.database_principals WHERE owning_principal_id=DATABASE_PRINCIPAL_ID(:name)"
                ),
                {"name": name},
            ).first()
            if owned:
                raise SQLExecutionError(code="sql_principal_permission_drift")
            parents = (
                connection.execute(
                    text(
                        "SELECT r.name FROM sys.database_role_members m JOIN sys.database_principals r ON r.principal_id=m.role_principal_id JOIN sys.database_principals u ON u.principal_id=m.member_principal_id WHERE u.name=:name"
                    ),
                    {"name": name},
                )
                .scalars()
                .all()
            )
            for parent in parents:
                connection.exec_driver_sql(f"ALTER ROLE {q(parent)} DROP MEMBER {q(name)}")
            permissions = connection.execute(
                text(
                    "SELECT p.permission_name, p.class, OBJECT_SCHEMA_NAME(p.major_id), OBJECT_NAME(p.major_id), COL_NAME(p.major_id,p.minor_id), SCHEMA_NAME(p.major_id) FROM sys.database_permissions p JOIN sys.database_principals u ON u.principal_id=p.grantee_principal_id WHERE u.name=:name"
                ),
                {"name": name},
            ).all()
            for permission, kind, schema, table, column, schema_target in permissions:
                target = (
                    f" ON OBJECT::{q(schema)}.{q(table)}"
                    if kind == 1
                    else f" ON SCHEMA::{q(schema_target)}"
                    if kind == 3
                    else ""
                )
                if kind not in {0, 1, 3}:
                    raise SQLExecutionError(code="sql_principal_permission_drift")
                columns = f" ({q(column)})" if column else ""
                connection.exec_driver_sql(f"REVOKE {permission}{target}{columns} FROM {q(name)}")
            # SQL Server ownership chaining bypasses underlying object grants.
            # Caller sessions receive no executable application modules.
            connection.exec_driver_sql(f"DENY EXECUTE TO {q(name)}")
            if desired["roles"].get(name, {}).get("login"):
                connection.exec_driver_sql(f"GRANT CONNECT TO {q(name)}")
            for table in Base.metadata.tables:
                connection.exec_driver_sql(
                    f"DENY SELECT, INSERT, UPDATE, DELETE ON OBJECT::dbo.{q(table)} TO {q(name)}"
                )
        for member, parent in desired["memberships"]:
            connection.exec_driver_sql(f"ALTER ROLE {q(parent)} ADD MEMBER {q(member)}")
        for name, schema, table, write in desired["privileges"]:
            permissions = "SELECT, INSERT, UPDATE, DELETE" if write else "SELECT"
            connection.exec_driver_sql(
                f"GRANT {permissions} ON OBJECT::{q(schema)}.{q(table)} TO {q(name)}"
            )

    def drop_roles(self, connection, names):
        q, dropped, kept = ms_identifier, [], []
        existing = {}
        for name, kind in connection.exec_driver_sql(
            "SELECT name, type FROM sys.database_principals WHERE name LIKE 'mt[_]%' "
            "UNION ALL SELECT name, 'L' FROM sys.server_principals WHERE type='S' AND name LIKE 'mt[_]%'"
        ):
            existing.setdefault(name, set()).add(kind.strip())
        for name in names:
            if name not in existing:
                continue
            needed = connection.execute(
                text(
                    "SELECT 1 FROM sys.schemas WHERE principal_id=DATABASE_PRINCIPAL_ID(:name) UNION ALL SELECT 1 FROM sys.objects WHERE principal_id=DATABASE_PRINCIPAL_ID(:name) UNION ALL SELECT 1 FROM sys.database_principals WHERE owning_principal_id=DATABASE_PRINCIPAL_ID(:name) UNION ALL SELECT 1 FROM sys.database_role_members WHERE role_principal_id=DATABASE_PRINCIPAL_ID(:name)"
                ),
                {"name": name},
            ).first()
            if needed:
                kept.append(name)
                continue
            try:
                # SQL Server refuses to drop a login that is still connected. That one keeps
                # its user too, and the others are dropped all the same.
                with connection.begin_nested():
                    for kind, statement in (("R", "ROLE"), ("S", "USER"), ("L", "LOGIN")):
                        if kind in existing[name]:
                            connection.exec_driver_sql(f"DROP {statement} {q(name)}")
            except DBAPIError:
                logger.warning("Role %s could not be dropped", name, exc_info=True)
                kept.append(name)
            else:
                dropped.append(name)
        return dropped, kept

    def configure(self, raw, *, write, timeout):
        raw.driver_connection.timeout = max(1, (timeout + 999) // 1000)
        with raw.cursor() as cursor:
            cursor.execute("SET XACT_ABORT ON")

    def submit(self, cursor, statement, parameters):
        cursor.execute(statement, tuple(parameters or ()))

    def cancel(self, connection, cursor):
        cursor.cancel()
