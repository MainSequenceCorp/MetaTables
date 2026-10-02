"""PostgreSQL roles, owner isolation, and extended-protocol caller sessions."""

from contextlib import ExitStack, contextmanager

from sqlalchemy import text

from metatables.api.backend.backends.access import DatabaseAccess
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.persistence.models import SQLSecurityState


def quote(value):
    return '"' + str(value).replace('"', '""') + '"'


# Objects outside the system catalogs that the login neither owns nor inherits.
# Setup revokes PUBLIC access and changes default privileges on every one of
# them, which PostgreSQL permits only to their owner.
FOREIGN_OBJECTS = """
WITH objects AS (
    SELECT 'schema' AS kind, n.nspname AS name, n.nspowner AS owner,
           'pg_namespace'::regclass AS classid, n.oid AS objid
    FROM pg_namespace n
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'table', n.nspname || '.' || c.relname, c.relowner, 'pg_class'::regclass, c.oid
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
      AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
    UNION ALL
    SELECT 'routine', n.nspname || '.' || p.proname, p.proowner, 'pg_proc'::regclass, p.oid
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
)
SELECT pg_get_userbyid(o.owner) AS owner, e.extname AS extension, count(*) AS objects,
       min(o.kind || ' ' || o.name) AS example
FROM objects o
LEFT JOIN pg_depend d ON d.classid = o.classid AND d.objid = o.objid AND d.deptype = 'e'
LEFT JOIN pg_extension e ON e.oid = d.refobjid
WHERE NOT pg_has_role(current_user, o.owner, 'MEMBER')
GROUP BY 1, 2
ORDER BY 3 DESC, 1
"""


class PostgreSQLAccess(DatabaseAccess):
    def prerequisite_problems(self, connection):
        login, database, owns_database, creates_roles = connection.execute(text(
            "SELECT current_user, current_database(), pg_has_role(current_user, d.datdba, 'MEMBER'), "
            "r.rolcreaterole OR r.rolsuper FROM pg_database d JOIN pg_roles r ON r.rolname = current_user "
            "WHERE d.datname = current_database()"
        )).one()
        problems = []
        if not owns_database:
            problems.append(f'{login} does not own database "{database}"')
        if not creates_roles:
            problems.append(f"{login} lacks CREATEROLE")
        for owner, extension, count, example in connection.execute(text(FOREIGN_OBJECTS)).all()[:3]:
            source = f" (extension {extension})" if extension else ""
            problems.append(f"{count} object(s) are owned by {owner}{source}, e.g. {example}")
        return problems

    def initialize(self, session):
        self.identity_secret()
        connection = session.connection()
        self._role(connection, "mt_owner")
        api = connection.exec_driver_sql("SELECT current_user").scalar()
        connection.exec_driver_sql(f"GRANT mt_owner TO {quote(api)}")
        database = connection.exec_driver_sql("SELECT current_database()").scalar()
        connection.exec_driver_sql("GRANT USAGE, CREATE ON SCHEMA public TO mt_owner")
        connection.exec_driver_sql(f"REVOKE ALL ON DATABASE {quote(database)} FROM PUBLIC")
        connection.exec_driver_sql("REVOKE ALL ON SCHEMA metatables FROM PUBLIC")
        connection.exec_driver_sql("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        state = session.get(SQLSecurityState, 1)
        if state is None:
            state = SQLSecurityState(id=1, ready=True, pending=True, manifest={})
            session.add(state)
        state.ready = True
        session.flush()
        self.reconcile(session, inspect_objects=True)

    def _role(self, connection, name, password=None):
        exists = connection.execute(
            text("SELECT 1 FROM pg_roles WHERE rolname=:name"), {"name": name}
        ).scalar()
        if not exists:
            connection.exec_driver_sql(f"CREATE ROLE {quote(name)} NOLOGIN")
        elevated = connection.execute(
            text(
                "SELECT rolsuper OR rolreplication OR rolbypassrls OR rolcreatedb FROM pg_roles WHERE rolname=:name"
            ),
            {"name": name},
        ).scalar()
        if elevated:
            raise SQLExecutionError(code="sql_principal_permission_drift")
        # Even NOSUPERUSER on an ordinary role requires superuser on PostgreSQL
        # 16+. Verify those attributes; only change attributes CREATEROLE owns.
        connection.exec_driver_sql(
            f"ALTER ROLE {quote(name)} NOCREATEROLE INHERIT CONNECTION LIMIT 8"
        )
        if password is not None:
            connection.execute(
                text(f"ALTER ROLE {quote(name)} LOGIN PASSWORD :password"), {"password": password}
            )
        else:
            connection.exec_driver_sql(f"ALTER ROLE {quote(name)} NOLOGIN")

    def secure_routines(self, connection, managed_roles):
        """Inspect only at initialization/schema changes/reconciliation."""
        invoker = self.role("invoker", "routines")
        self._role(connection, invoker)
        schemas = (
            connection.exec_driver_sql(
                "SELECT nspname FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'"
            )
            .scalars()
            .all()
        )
        for schema in schemas:
            connection.exec_driver_sql(
                f"REVOKE ALL ON ALL TABLES IN SCHEMA {quote(schema)} FROM PUBLIC"
            )
            if schema != "metatables":
                connection.exec_driver_sql(
                    f"GRANT USAGE ON SCHEMA {quote(schema)} TO {quote(invoker)}"
                )
        public_columns = connection.exec_driver_sql(
            "SELECT n.nspname, c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(a.attacl) acl WHERE acl.grantee=0 AND n.nspname !~ '^pg_'"
        ).all()
        for schema, table, column in public_columns:
            connection.exec_driver_sql(
                f"REVOKE ALL ({quote(column)}) ON TABLE {quote(schema)}.{quote(table)} FROM PUBLIC"
            )
        owners = (
            connection.exec_driver_sql(
                "SELECT DISTINCT r.rolname FROM pg_proc p JOIN pg_roles r ON r.oid=p.proowner JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"
            )
            .scalars()
            .all()
        )
        owners = set(owners) | {
            "mt_owner",
            connection.exec_driver_sql("SELECT current_user").scalar(),
        }
        for owner in owners:
            # Defaults must be global; per-schema defaults cannot revoke a global grant.
            connection.exec_driver_sql(
                f"ALTER DEFAULT PRIVILEGES FOR ROLE {quote(owner)} REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"
            )
            connection.exec_driver_sql(
                f"ALTER DEFAULT PRIVILEGES FOR ROLE {quote(owner)} REVOKE ALL ON TABLES FROM PUBLIC"
            )
        existing = set(connection.exec_driver_sql("SELECT rolname FROM pg_roles").scalars())
        grantees = "PUBLIC, " + ", ".join(
            quote(role) for role in sorted((set(managed_roles) | {invoker}) & existing)
        )
        for schema in schemas:
            for noun in ("FUNCTIONS", "PROCEDURES"):
                connection.exec_driver_sql(
                    f"REVOKE ALL ON ALL {noun} IN SCHEMA {quote(schema)} FROM {grantees}"
                )
                if schema != "metatables":
                    connection.exec_driver_sql(
                        f"GRANT EXECUTE ON ALL {noun} IN SCHEMA {quote(schema)} TO {quote(invoker)}"
                    )
        # Revoke elevated routines within the same transaction before publishing
        # permissions. Batch schema grants avoid an objects-by-principals loop.
        routines = connection.exec_driver_sql(
            "SELECT n.nspname, p.proname, pg_get_function_identity_arguments(p.oid), p.prokind FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE p.prosecdef AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"
        ).all()
        for schema, name, arguments, kind in routines:
            noun = "PROCEDURE" if kind == "p" else "FUNCTION"
            target = f"{quote(schema)}.{quote(name)}({arguments})"
            connection.exec_driver_sql(f"REVOKE ALL ON {noun} {target} FROM {quote(invoker)}")

    def validate_table(self, connection, table):
        schema = table.physical_schema or "public"
        if schema in {"metatables", "information_schema"} or schema.startswith(
            ("pg_", "_timescaledb_")
        ):
            raise SQLExecutionError(code="catalog_table_registration_denied")
        relation = f"{quote(schema)}.{quote(table.physical_table_name)}"
        row = connection.execute(
            text("SELECT oid, relkind FROM pg_class WHERE oid=to_regclass(:relation)"),
            {"relation": relation},
        ).first()
        if row is not None and row.relkind == "v":
            if table.table_contract.get("physical", {}).get("relation_kind", "table") != "view":
                raise SQLExecutionError(code="relation_kind_mismatch")
            self.backend.tables.relations.validate_runtime_view(connection, schema, table.physical_table_name)
            return False
        if row is None or row.relkind not in {"r", "p"}:
            raise SQLExecutionError(code="ordinary_table_required")
        cascade = connection.execute(
            text(
                "SELECT 1 FROM pg_constraint WHERE contype='f' AND (conrelid=:oid OR confrelid=:oid) AND (confdeltype NOT IN ('a','r') OR confupdtype NOT IN ('a','r')) LIMIT 1"
            ),
            {"oid": row.oid},
        ).first()
        if cascade:
            raise SQLExecutionError(code="cascading_foreign_key_unsupported")
        trigger = connection.execute(
            text(
                "SELECT 1 FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid WHERE t.tgrelid=:oid AND NOT t.tgisinternal AND p.prosecdef LIMIT 1"
            ),
            {"oid": row.oid},
        ).first()
        connection.exec_driver_sql(f"REVOKE ALL ON TABLE {relation} FROM PUBLIC")
        if table.management_mode == "platform_managed":
            connection.exec_driver_sql(f"ALTER TABLE {relation} OWNER TO mt_owner")
        return trigger is None

    def reconcile(self, session, *, inspect_objects=False):
        if inspect_objects:
            state = session.get(SQLSecurityState, 1)
            roles = set(self.plan(session)["roles"]) | set(
                (state.manifest if state else {}).get("roles", {})
            )
            self.secure_routines(session.connection(), roles)
        return super().reconcile(session, inspect_objects=inspect_objects)

    def apply(self, session, desired, previous):
        connection = session.connection()
        connection.engine.hide_parameters = True
        roles = desired["roles"]
        invoker = self.role("invoker", "routines")
        self._role(connection, invoker)
        database = connection.exec_driver_sql("SELECT current_database()").scalar()
        for name, definition in roles.items():
            self._role(connection, name, self.password(name) if definition["login"] else None)
        names = set(roles) | set(previous.get("roles", {})) | {invoker}
        schemas = (
            connection.exec_driver_sql(
                "SELECT nspname FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'"
            )
            .scalars()
            .all()
        )
        for name in sorted(names):
            owned = connection.execute(
                text(
                    "SELECT 1 FROM pg_class WHERE relowner=(SELECT oid FROM pg_roles WHERE rolname=:name) UNION ALL SELECT 1 FROM pg_namespace WHERE nspowner=(SELECT oid FROM pg_roles WHERE rolname=:name) UNION ALL SELECT 1 FROM pg_proc WHERE proowner=(SELECT oid FROM pg_roles WHERE rolname=:name) UNION ALL SELECT 1 FROM pg_database WHERE datdba=(SELECT oid FROM pg_roles WHERE rolname=:name)"
                ),
                {"name": name},
            ).first()
            if owned:
                raise SQLExecutionError(code="sql_principal_permission_drift")
            # Repair inherited drift as well as direct table privileges.
            parents = (
                connection.execute(
                    text(
                        "SELECT parent.rolname FROM pg_auth_members m JOIN pg_roles child ON child.oid=m.member JOIN pg_roles parent ON parent.oid=m.roleid WHERE child.rolname=:name"
                    ),
                    {"name": name},
                )
                .scalars()
                .all()
            )
            for parent in parents:
                connection.exec_driver_sql(f"REVOKE {quote(parent)} FROM {quote(name)}")
            connection.exec_driver_sql(
                f"REVOKE ALL ON DATABASE {quote(database)} FROM {quote(name)}"
            )
            for schema in schemas:
                connection.exec_driver_sql(
                    f"REVOKE ALL ON SCHEMA {quote(schema)} FROM {quote(name)}"
                )
                connection.exec_driver_sql(
                    f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {quote(schema)} FROM {quote(name)}"
                )
                connection.exec_driver_sql(
                    f"REVOKE ALL ON ALL TABLES IN SCHEMA {quote(schema)} FROM {quote(name)}"
                )
            # Table-level REVOKE does not remove separately granted column ACLs.
            columns = connection.execute(
                text(
                    "SELECT n.nspname, c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(a.attacl) acl JOIN pg_roles r ON r.oid=acl.grantee WHERE r.rolname=:name AND n.nspname !~ '^pg_'"
                ),
                {"name": name},
            ).all()
            for schema, table, column in columns:
                connection.exec_driver_sql(
                    f"REVOKE ALL ({quote(column)}) ON TABLE {quote(schema)}.{quote(table)} FROM {quote(name)}"
                )
            if name in roles and roles[name]["login"]:
                connection.exec_driver_sql(
                    f"GRANT CONNECT ON DATABASE {quote(database)} TO {quote(name)}"
                )
                connection.exec_driver_sql(f"GRANT {quote(invoker)} TO {quote(name)}")
        for schema in schemas:
            if schema != "metatables":
                connection.exec_driver_sql(
                    f"GRANT USAGE ON SCHEMA {quote(schema)} TO {quote(invoker)}"
                )
        for member, parent in desired["memberships"]:
            connection.exec_driver_sql(f"GRANT {quote(parent)} TO {quote(member)}")
        for name, schema, table, write in desired["privileges"]:
            connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA {quote(schema)} TO {quote(name)}")
            permissions = "SELECT, INSERT, UPDATE, DELETE" if write else "SELECT"
            connection.exec_driver_sql(
                f"GRANT {permissions} ON TABLE {quote(schema)}.{quote(table)} TO {quote(name)}"
            )

    @contextmanager
    def connection(self, identity, *, write, timeout):
        import psycopg

        from metatables.api.backend.backends.adapters.postgresql_connection import _tls_file

        settings = self.source.connection
        with ExitStack() as resources:
            args = dict(
                host=settings.host,
                port=settings.port,
                dbname=settings.database_name,
                user=identity.role,
                password=identity.password,
                sslmode=settings.ssl_mode,
                connect_timeout=5,
                options=f"-c statement_timeout={int(timeout)} -c search_path=public,pg_catalog",
            )
            for key, material in (
                ("sslrootcert", settings.tls_ca_certificate),
                ("sslcert", settings.tls_client_certificate),
                ("sslkey", settings.tls_client_key),
            ):
                path = _tls_file(resources, material)
                if path:
                    args[key] = path
            with psycopg.connect(**args) as connection:
                connection.read_only = not write
                yield connection
                if connection.closed and not write:
                    return
                try:
                    connection.commit()
                except psycopg.OperationalError:
                    raise SQLExecutionError(
                        code="sql_write_outcome_unknown" if write else "compiled_sql_database_error"
                    ) from None

    def submit(self, cursor, statement, parameters):
        # prepare=True forces extended protocol even when there are no parameters.
        cursor.execute(statement, parameters or None, prepare=True)

    def result_cursor(self, connection):
        from .streaming import StreamingCursor
        return StreamingCursor(connection)

    def close_result(self, connection, cursor, *, incomplete=False):
        if incomplete:
            try:
                self.cancel(connection, cursor)
            finally:
                connection.close()
        cursor.close()

    def cancel(self, connection, cursor):
        try:
            connection.cancel_safe(timeout=5)
        except Exception:
            connection.close()
