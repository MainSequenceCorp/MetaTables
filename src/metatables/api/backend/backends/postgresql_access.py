"""PostgreSQL roles, owner isolation, and extended-protocol caller sessions."""

import logging
from contextlib import contextmanager

from sqlalchemy import text

from metatables.api.backend.backends.access import DatabaseAccess, manifest_changes
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.persistence.models import SQLSecurityState

logger = logging.getLogger(__name__)


def quote(value):
    return '"' + str(value).replace('"', '""') + '"'


# MetaTables secures only objects this login owns, directly or through
# membership (mt_owner). PUBLIC access to anything else in the database is its
# administrator's responsibility (ADR 0007, amended 2026-10-02).
OWNED = "pg_has_role(current_user, {owner}, 'MEMBER')"
USER_SCHEMA = "{schema} !~ '^pg_' AND {schema} <> 'information_schema'"


class PostgreSQLAccess(DatabaseAccess):
    incremental = True

    def prerequisite_problems(self, connection):
        schema = getattr(self.source.connection, "default_schema", None) or "public"
        login, database, creates_roles, creates_schemas, catalog_owner, tables = connection.execute(text(
            "SELECT current_user, current_database(), r.rolcreaterole OR r.rolsuper, "
            "has_database_privilege(current_database(), 'CREATE'), "
            "(SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'metatables' "
            "AND NOT pg_has_role(current_user, nspowner, 'MEMBER')), "
            "(SELECT has_schema_privilege(oid, 'USAGE') AND has_schema_privilege(oid, 'CREATE') "
            "FROM pg_namespace WHERE nspname = :schema) "
            "FROM pg_roles r WHERE r.rolname = current_user"
        ), {"schema": schema}).one()
        problems = []
        if not creates_roles:
            problems.append(f"{login} lacks CREATEROLE")
        if catalog_owner:
            problems.append(f'schema "metatables" belongs to {catalog_owner}')
        elif not creates_schemas:
            problems.append(f'{login} cannot create schemas in database "{database}"')
        if not tables:
            problems.append(f'{login} cannot create tables in schema "{schema}"')
        return problems

    def initialize(self, session):
        self.identity_secret()
        connection = session.connection()
        self._role(connection, "mt_owner")
        api = connection.exec_driver_sql("SELECT current_user").scalar()
        connection.exec_driver_sql(f"GRANT mt_owner TO {quote(api)}")
        if connection.exec_driver_sql(
            "SELECT has_schema_privilege(oid, 'CREATE WITH GRANT OPTION') FROM pg_namespace WHERE nspname='public'"
        ).scalar():
            connection.exec_driver_sql("GRANT USAGE, CREATE ON SCHEMA public TO mt_owner")
        connection.exec_driver_sql("REVOKE ALL ON SCHEMA metatables FROM PUBLIC")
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

    def owned_schemas(self, connection):
        return connection.exec_driver_sql(
            "SELECT nspname FROM pg_namespace WHERE " + USER_SCHEMA.format(schema="nspname")
            + " AND " + OWNED.format(owner="nspowner")
        ).scalars().all()

    def secure_routines(self, connection, managed_roles):
        """Inspect only at initialization/schema changes/reconciliation.

        Covers the objects this login owns; other owners' objects are left to
        the database administrator.
        """
        invoker = self.role("invoker", "routines")
        self._role(connection, invoker)
        for schema in self.owned_schemas(connection):
            if schema != "metatables":
                connection.exec_driver_sql(
                    f"GRANT USAGE ON SCHEMA {quote(schema)} TO {quote(invoker)}"
                )
        public_tables = connection.exec_driver_sql(
            "SELECT DISTINCT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "CROSS JOIN LATERAL aclexplode(c.relacl) acl WHERE acl.grantee=0 AND c.relkind IN ('r','p','v','m','f') AND "
            + USER_SCHEMA.format(schema="n.nspname") + " AND " + OWNED.format(owner="c.relowner")
        ).all()
        for schema, table in public_tables:
            connection.exec_driver_sql(f"REVOKE ALL ON TABLE {quote(schema)}.{quote(table)} FROM PUBLIC")
        public_columns = connection.exec_driver_sql(
            "SELECT n.nspname, c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(a.attacl) acl "
            "WHERE acl.grantee=0 AND n.nspname !~ '^pg_' AND " + OWNED.format(owner="c.relowner")
        ).all()
        for schema, table, column in public_columns:
            connection.exec_driver_sql(
                f"REVOKE ALL ({quote(column)}) ON TABLE {quote(schema)}.{quote(table)} FROM PUBLIC"
            )
        owners = connection.exec_driver_sql(
            "SELECT DISTINCT r.rolname FROM pg_proc p JOIN pg_roles r ON r.oid=p.proowner "
            "JOIN pg_namespace n ON n.oid=p.pronamespace WHERE " + USER_SCHEMA.format(schema="n.nspname")
            + " AND " + OWNED.format(owner="p.proowner")
        ).scalars().all()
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
        # Restricted callers never execute routines with elevated owner privileges.
        routines = connection.exec_driver_sql(
            "SELECT n.nspname, p.proname, pg_get_function_identity_arguments(p.oid), p.prosecdef "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE "
            + USER_SCHEMA.format(schema="n.nspname") + " AND " + OWNED.format(owner="p.proowner")
        ).all()
        for schema, name, arguments, elevated in routines:
            target = f"{quote(schema)}.{quote(name)}({arguments})"
            connection.exec_driver_sql(f"REVOKE ALL ON ROUTINE {target} FROM {grantees}")
            if schema != "metatables" and not elevated:
                connection.exec_driver_sql(f"GRANT EXECUTE ON ROUTINE {target} TO {quote(invoker)}")

    def validate_table(self, connection, table):
        schema = table.physical_schema or "public"
        if schema in {"metatables", "information_schema"} or schema.startswith(
            ("pg_", "_timescaledb_")
        ):
            raise SQLExecutionError(code="catalog_table_registration_denied")
        relation = f"{quote(schema)}.{quote(table.physical_table_name)}"
        row = connection.execute(
            text("SELECT oid, relkind, " + OWNED.format(owner="relowner") + " AS owned FROM pg_class WHERE oid=to_regclass(:relation)"),
            {"relation": relation},
        ).first()
        if row is not None and row.relkind == "v":
            if table.table_contract.get("physical", {}).get("relation_kind", "table") != "view":
                raise SQLExecutionError(code="relation_kind_mismatch")
            self.backend.tables.relations.validate_runtime_view(connection, schema, table.physical_table_name)
            return False
        if row is None or row.relkind not in {"r", "p"}:
            raise SQLExecutionError(code="ordinary_table_required")
        trigger = connection.execute(
            text(
                "SELECT 1 FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid WHERE t.tgrelid=:oid AND NOT t.tgisinternal AND p.prosecdef LIMIT 1"
            ),
            {"oid": row.oid},
        ).first()
        if row.owned:
            connection.exec_driver_sql(f"REVOKE ALL ON TABLE {relation} FROM PUBLIC")
        if table.management_mode == "platform_managed":
            # Timescale runs policy jobs as the hypertable owner, which must log in (ADR 0015).
            from metatables.api.backend.backends.timescale import is_hypertable

            hypertable = self.source.class_type == "timescale_db" and is_hypertable(
                connection, schema, table.physical_table_name
            )
            owner = "CURRENT_USER" if hypertable else "mt_owner"
            connection.exec_driver_sql(f"ALTER TABLE {relation} OWNER TO {owner}")
        return trigger is None

    def cascade_targets(self, connection, table):
        relation = f"{quote(table.physical_schema or 'public')}.{quote(table.physical_table_name)}"
        # Partition copies (conparentid) act on behalf of the top-level constraint.
        rows = connection.execute(
            text(
                "SELECT n.nspname, c.relname, k.confdeltype, k.confupdtype "
                "FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE k.contype='f' AND k.conparentid=0 "
                "AND k.confrelid=to_regclass(:relation) "
                "AND (k.confdeltype NOT IN ('a','r') OR k.confupdtype NOT IN ('a','r'))"
            ),
            {"relation": relation},
        ).all()
        actions = {"a": "no action", "r": "restrict", "c": "cascade", "n": "set null", "d": "set default"}
        targets = {(schema, name, actions[delete], actions[update]) for schema, name, delete, update in rows}
        if targets and connection.execute(
            text("SELECT to_regclass('_timescaledb_catalog.chunk') IS NOT NULL")
        ).scalar():
            # Chunk constraints modify their hypertable's rows.
            for schema, name, delete, update in list(targets):
                hypertable = connection.execute(
                    text(
                        "SELECT h.schema_name, h.table_name FROM _timescaledb_catalog.chunk c "
                        "JOIN _timescaledb_catalog.hypertable h ON h.id=c.hypertable_id "
                        "WHERE c.schema_name=:schema AND c.table_name=:name"
                    ),
                    {"schema": schema, "name": name},
                ).first()
                if hypertable:
                    targets.discard((schema, name, delete, update))
                    targets.add((*hypertable, delete, update))
        return targets

    def object_fingerprint(self, connection):
        """What the routine sweep secures: owned schemas and routines, and PUBLIC grants.

        A change to any of them, such as a migration that adds a routine or grants
        to PUBLIC, makes the next reconciliation sweep them again.
        """
        schemas = USER_SCHEMA.format(schema="n.nspname")
        return connection.execute(text(
            "SELECT md5(concat_ws('|', "
            "(SELECT string_agg(n.oid::text, ',' ORDER BY n.oid) FROM pg_namespace n WHERE "
            + schemas + " AND " + OWNED.format(owner="n.nspowner") + "), "
            "(SELECT string_agg(p.oid::text || ':' || p.prosecdef::text, ',' ORDER BY p.oid) "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE "
            + schemas + " AND " + OWNED.format(owner="p.proowner") + "), "
            "(SELECT count(*)::text FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "CROSS JOIN LATERAL aclexplode(c.relacl) acl WHERE acl.grantee=0 AND "
            + schemas + " AND " + OWNED.format(owner="c.relowner") + "), "
            "(SELECT count(*)::text FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(a.attacl) acl "
            "WHERE acl.grantee=0 AND n.nspname !~ '^pg_' AND " + OWNED.format(owner="c.relowner") + ")"
            "))"
        )).scalar()

    def reconcile(self, session, *, inspect_objects=False, tables=None):
        state = session.get(SQLSecurityState, 1)
        manifest = (state.manifest if state else None) or {}
        connection = session.connection()
        objects = self.object_fingerprint(connection)
        if inspect_objects or manifest.get("objects") != objects:
            roles = set(self.plan(session)["roles"]) | set(manifest.get("roles", {}))
            self.secure_routines(connection, roles)
            objects = self.object_fingerprint(connection)
        super().reconcile(session, inspect_objects=inspect_objects, tables=tables)
        state = session.get(SQLSecurityState, 1)
        state.manifest = {**state.manifest, "objects": objects}
        session.flush()

    def apply(self, session, desired, previous, *, full=True):
        connection = session.connection()
        connection.engine.hide_parameters = True
        invoker = self.role("invoker", "routines")
        database = connection.exec_driver_sql("SELECT current_database()").scalar()
        changes = None if full else manifest_changes(previous, desired)
        if changes is None:
            return self._apply_all(connection, desired, previous, database=database, invoker=invoker)
        roles = desired["roles"]
        for name in sorted(changes.reset):
            self._role(connection, name, self.password(name) if roles[name]["login"] else None)
        for name in sorted(changes.reset | changes.retired):
            login = name in roles and bool(roles[name]["login"])
            self._reset_role(connection, name, login=login, database=database, invoker=invoker)
        for member, parent in changes.revoke_memberships:
            connection.exec_driver_sql(f"REVOKE {quote(parent)} FROM {quote(member)}")
        for name, schema, table, _ in changes.revoke_privileges:
            relation = f"{quote(schema)}.{quote(table)}"
            # A dropped table took its grants with it.
            if connection.execute(text("SELECT to_regclass(:relation) IS NOT NULL"), {"relation": relation}).scalar():
                connection.exec_driver_sql(f"REVOKE ALL ON TABLE {relation} FROM {quote(name)}")
        for name, schema in changes.revoke_schemas:
            if connection.execute(text("SELECT to_regnamespace(:schema) IS NOT NULL"), {"schema": quote(schema)}).scalar():
                connection.exec_driver_sql(f"REVOKE USAGE ON SCHEMA {quote(schema)} FROM {quote(name)}")
        for member, parent in changes.grant_memberships:
            connection.exec_driver_sql(f"GRANT {quote(parent)} TO {quote(member)}")
        for schema in sorted({schema for _, schema, _, _ in changes.grant_privileges} - {"metatables"}):
            connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA {quote(schema)} TO {quote(invoker)}")
        self._grant_privileges(connection, changes.grant_privileges)

    def _apply_all(self, connection, desired, previous, *, database, invoker):
        """The full rebuild: every role is reset and granted again, repairing drift."""
        roles = desired["roles"]
        self._role(connection, invoker)
        for name, definition in roles.items():
            self._role(connection, name, self.password(name) if definition["login"] else None)
        names = set(roles) | set(previous.get("roles", {})) | {invoker}
        schemas = self.owned_schemas(connection)
        for name in sorted(names):
            login = name in roles and bool(roles[name]["login"])
            self._reset_role(connection, name, login=login, database=database, invoker=invoker)
        for schema in schemas:
            if schema != "metatables":
                connection.exec_driver_sql(
                    f"GRANT USAGE ON SCHEMA {quote(schema)} TO {quote(invoker)}"
                )
        for member, parent in desired["memberships"]:
            connection.exec_driver_sql(f"GRANT {quote(parent)} TO {quote(member)}")
        self._grant_privileges(connection, desired["privileges"])

    def _grant_privileges(self, connection, privileges):
        for name, schema, table, write in privileges:
            connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA {quote(schema)} TO {quote(name)}")
            permissions = "SELECT, INSERT, UPDATE, DELETE" if write else "SELECT"
            connection.exec_driver_sql(
                f"GRANT {permissions} ON TABLE {quote(schema)}.{quote(table)} TO {quote(name)}"
            )

    def _reset_role(self, connection, name, *, login, database, invoker):
        """Leave ``name`` with only CONNECT and the routine invoker, if it logs in."""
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
        # Revoke this role's grants on owned objects; other owners' grants are theirs.
        granted = connection.execute(
            text(
                "SELECT 'SCHEMA', quote_ident(n.nspname) FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) acl "
                "JOIN pg_roles r ON r.oid=acl.grantee WHERE r.rolname=:name AND " + OWNED.format(owner="n.nspowner")
                + " UNION SELECT CASE WHEN c.relkind='S' THEN 'SEQUENCE' ELSE 'TABLE' END, "
                "quote_ident(n.nspname) || '.' || quote_ident(c.relname) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(c.relacl) acl "
                "JOIN pg_roles r ON r.oid=acl.grantee WHERE r.rolname=:name AND " + OWNED.format(owner="c.relowner")
            ),
            {"name": name},
        ).all()
        for kind, target in granted:
            connection.exec_driver_sql(f"REVOKE ALL ON {kind} {target} FROM {quote(name)}")
        # Table-level REVOKE does not remove separately granted column ACLs.
        columns = connection.execute(
            text(
                "SELECT n.nspname, c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(a.attacl) acl JOIN pg_roles r ON r.oid=acl.grantee WHERE r.rolname=:name AND n.nspname !~ '^pg_' AND "
                + OWNED.format(owner="c.relowner")
            ),
            {"name": name},
        ).all()
        for schema, table, column in columns:
            connection.exec_driver_sql(
                f"REVOKE ALL ({quote(column)}) ON TABLE {quote(schema)}.{quote(table)} FROM {quote(name)}"
            )
        if login:
            connection.exec_driver_sql(
                f"GRANT CONNECT ON DATABASE {quote(database)} TO {quote(name)}"
            )
            connection.exec_driver_sql(f"GRANT {quote(invoker)} TO {quote(name)}")

    @contextmanager
    def connection(self, identity, *, write, timeout):
        import psycopg

        from metatables.api.backend.backends.adapters.postgresql_connection import login_session
        from metatables.api.request_timing import database_time

        @database_time
        def begin(connection):
            # A reused connection keeps nothing: every use sets its own (ADR 0022).
            connection.read_only = not write
            connection.execute(
                "SELECT set_config('statement_timeout', %s, true), "
                "set_config('search_path', 'public,pg_catalog', true)",
                (str(int(timeout)),),
                prepare=False,
            )

        with login_session(
            self.source.connection, identity.role, identity.password, prepare=begin
        ) as connection:
            yield connection
            if connection.closed and not write:
                return
            try:
                connection.commit()
            except psycopg.OperationalError as exc:
                raise SQLExecutionError(
                    code="sql_write_outcome_unknown" if write else "compiled_sql_database_error"
                ) from exc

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
        from metatables.api.backend.backends.connection_pool import discard

        # A cancel can land after its statement; the next use must never receive it.
        discard(connection)
        try:
            connection.cancel_safe(timeout=5)
        except Exception:
            logger.warning("Query cancellation failed; closing the connection", exc_info=True)
            connection.close()
