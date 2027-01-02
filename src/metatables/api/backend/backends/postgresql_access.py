"""PostgreSQL roles, owner isolation, and extended-protocol caller sessions."""

import json
import logging
from collections import defaultdict
from contextlib import contextmanager
from hashlib import sha256

from sqlalchemy import text
from sqlalchemy.orm import defer

from metatables.api.backend.backends.access import (
    DatabaseAccess,
    PrincipalRow,
    SecurityStateRow,
    manifest_changes,
    ordinary_table_required,
    retired_roles,
)
from metatables.api.backend.backends.catalog import POSTGRESQL_BATCH_SECONDS
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.operations.bootstrap_timing import bootstrap_phase
from metatables.api.backend.persistence.models import SQLSecurityState
from metatables.api.request_timing import catalog_lock_wait, commit_time

logger = logging.getLogger(__name__)


def quote(value):
    return '"' + str(value).replace('"', '""') + '"'


# MetaTables secures only objects this login owns, directly or through
# membership (mt_owner). PUBLIC access to anything else in the database is its
# administrator's responsibility (ADR 0007, amended 2026-10-02).
OWNED = "pg_has_role(current_user, {owner}, 'MEMBER')"
# TimescaleDB's internal schemas are never read or changed: chunks inherit their
# hypertable's grants, and MetaTables does nothing related to them (MetaTables #66).
# Auto Ontology's schema is its own login's alone: no caller may be let into it (ADR 0038).
MANAGED_SCHEMA = "{schema} !~ '^(pg_|_timescaledb_)' AND {schema} NOT IN ('information_schema', 'auto_ontology')"
# Statements that return nothing go to the server in batches, one round trip each.
STATEMENT_BATCH = 500
WRITE = ("SELECT", "INSERT", "UPDATE", "DELETE")
ORDER = ("USAGE", "CONNECT", *WRITE)
ACTIONS = {"a": "no action", "r": "restrict", "c": "cascade", "n": "set null", "d": "set default"}
# What the named roles actually hold, in one query: whether they own anything,
# their memberships, and their grants on the database, on schemas, and on the
# relations this login owns or the plan names (a column row carries the column
# name as its privilege).
STATE = (
    "WITH managed AS (SELECT oid, rolname FROM pg_roles WHERE rolname = ANY(CAST(:roles AS text[]))), "
    "scoped AS (SELECT to_regclass(format('%I.%I', value->>0, value->>1)) AS oid "
    "FROM jsonb_array_elements(CAST(:relations AS jsonb))), "
    "relations AS (SELECT c.oid, c.relacl, c.relkind, n.nspname, c.relname, "
    + OWNED.format(owner="c.relowner") + " AS owned FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S') AND " + MANAGED_SCHEMA.format(schema="n.nspname")
    + " AND (" + OWNED.format(owner="c.relowner") + " OR c.oid IN (SELECT oid FROM scoped))) "
    "SELECT 'owner' AS kind, m.rolname AS role, NULL AS object_kind, NULL AS schema_name, NULL AS object_name, "
    "NULL AS privilege, false AS grantable, true AS owned FROM managed m "
    "WHERE EXISTS (SELECT 1 FROM pg_class WHERE relowner = m.oid) "
    "OR EXISTS (SELECT 1 FROM pg_namespace WHERE nspowner = m.oid) "
    "OR EXISTS (SELECT 1 FROM pg_proc WHERE proowner = m.oid) "
    "OR EXISTS (SELECT 1 FROM pg_database WHERE datdba = m.oid) "
    "UNION ALL SELECT 'member', m.rolname, NULL, NULL, p.rolname, NULL, false, true "
    "FROM pg_auth_members a JOIN managed m ON m.oid = a.member JOIN pg_roles p ON p.oid = a.roleid "
    "UNION ALL SELECT 'grant', m.rolname, CASE WHEN r.relkind = 'S' THEN 'SEQUENCE' ELSE 'TABLE' END, "
    "r.nspname, r.relname, acl.privilege_type, acl.is_grantable, r.owned "
    "FROM relations r CROSS JOIN LATERAL aclexplode(r.relacl) acl JOIN managed m ON m.oid = acl.grantee "
    "UNION ALL SELECT 'column', m.rolname, 'TABLE', r.nspname, r.relname, a.attname, false, r.owned "
    "FROM relations r JOIN pg_attribute a ON a.attrelid = r.oid AND a.attnum > 0 AND a.attacl IS NOT NULL "
    "CROSS JOIN LATERAL aclexplode(a.attacl) acl JOIN managed m ON m.oid = acl.grantee "
    "UNION ALL SELECT 'grant', m.rolname, 'SCHEMA', n.nspname, NULL, acl.privilege_type, acl.is_grantable, "
    + OWNED.format(owner="n.nspowner") + " FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) acl "
    "JOIN managed m ON m.oid = acl.grantee WHERE " + MANAGED_SCHEMA.format(schema="n.nspname") + " "
    "UNION ALL SELECT 'grant', m.rolname, 'DATABASE', NULL, NULL, acl.privilege_type, acl.is_grantable, true "
    "FROM pg_database d CROSS JOIN LATERAL aclexplode(d.datacl) acl JOIN managed m ON m.oid = acl.grantee "
    "WHERE d.datname = current_database() "
    # Where this login may grant at all; elsewhere a GRANT changes nothing.
    "UNION ALL SELECT 'authority', NULL, 'SCHEMA', n.nspname, NULL, NULL, false, true FROM pg_namespace n "
    "WHERE " + MANAGED_SCHEMA.format(schema="n.nspname") + " AND (" + OWNED.format(owner="n.nspowner")
    + " OR has_schema_privilege(n.oid, 'USAGE WITH GRANT OPTION')) "
    "UNION ALL SELECT 'authority', NULL, 'DATABASE', NULL, NULL, NULL, false, true FROM pg_database d "
    "WHERE d.datname = current_database() AND (" + OWNED.format(owner="d.datdba")
    + " OR has_database_privilege(d.oid, 'CONNECT WITH GRANT OPTION'))"
)
# A full check counts every statement it sends on its connection, for its record.
SENT = "metatables_security_statements"


def _counted(connection, count):
    if SENT in connection.info:
        connection.info[SENT] += count
    return count


# Command tags of transaction control. COMMIT AND CHAIN and ROLLBACK AND CHAIN leave a
# new transaction open without the API's settings, so the status alone cannot see them.
TRANSACTION_CONTROL_TAGS = frozenset({
    "BEGIN", "START TRANSACTION", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE",
    "PREPARE TRANSACTION", "COMMIT PREPARED", "ROLLBACK PREPARED",
})


# The relations this transaction wrote (MetaTables #117). INSERT, UPDATE, DELETE and MERGE
# lock their target, and a foreign key's action the table it changes, in ROW EXCLUSIVE
# mode until the transaction ends; a hypertable's statement locks the hypertable itself.
# Caller SQL may have changed search_path, so every name and operator is qualified.
WRITTEN_RELATIONS = (
    "SELECT n.nspname, c.relname FROM pg_catalog.pg_locks AS l "
    "JOIN pg_catalog.pg_class AS c ON c.oid OPERATOR(pg_catalog.=) l.relation "
    "JOIN pg_catalog.pg_namespace AS n ON n.oid OPERATOR(pg_catalog.=) c.relnamespace "
    "WHERE l.pid OPERATOR(pg_catalog.=) pg_catalog.pg_backend_pid() "
    "AND l.mode OPERATOR(pg_catalog.=) 'RowExclusiveLock'"
)


# The shared guard and the rows a fast admission compares, in one round trip
# (MetaTables #115). Each statement takes its own snapshot, so the rows are read
# once the guard is held, as the separate statements read them. The last column is how
# long the guard took (#207).
GUARDED_ADMISSION = (
    "SET LOCAL lock_timeout = {timeout}; "
    "SELECT id FROM metatables.sql_security_state WHERE id = 1 FOR SHARE; "
    "SELECT s.ready, s.pending, p.user_uid, p.teams, p.is_admin, p.credential_revision, p.branch_uid, "
    f"{POSTGRESQL_BATCH_SECONDS} AS lock_seconds "
    "FROM metatables.sql_security_state s "
    "LEFT JOIN metatables.sql_principal p ON p.user_uid = CAST(:user_uid AS uuid) "
    "WHERE s.id = 1"
)
# One caller's part of the applied manifest: which of its roles it holds, and its logins'
# memberships. No row when the manifest is not a complete one. The rest stays on the
# server: it names every role and table of the runtime (#203).
CALLER_MANIFEST = (
    "SELECT (SELECT json_object_agg(held.key, held.value) FROM json_each(manifest->'roles') AS held "
    "WHERE held.key = ANY(CAST(:names AS text[]))) AS roles, "
    "(SELECT json_agg(held.pair) FROM json_array_elements(manifest->'memberships') AS held(pair) "
    "WHERE held.pair->>0 = ANY(CAST(:logins AS text[]))) AS memberships "
    "FROM metatables.sql_security_state WHERE id = 1 AND json_typeof(manifest->'roles') = 'object' "
    "AND json_typeof(manifest->'memberships') = 'array' AND json_typeof(manifest->'privileges') = 'array'"
)
# Replaces one caller's part of the manifest where it is stored, memberships in the
# plan's order.
STORE_CALLER = (
    "UPDATE metatables.sql_security_state SET manifest = CAST(CAST(manifest AS jsonb) || jsonb_build_object("
    "'roles', CAST(manifest->'roles' AS jsonb) || CAST(:roles AS jsonb), 'memberships', "
    "(SELECT json_agg(kept.pair ORDER BY (kept.pair->>0) COLLATE \"C\", (kept.pair->>1) COLLATE \"C\") FROM ("
    "SELECT held.pair FROM json_array_elements(manifest->'memberships') AS held(pair) "
    "WHERE held.pair->>0 <> ALL(CAST(:logins AS text[])) "
    "UNION ALL SELECT own.pair FROM json_array_elements(CAST(:memberships AS json)) AS own(pair)"
    ") AS kept)) AS json) WHERE id = 1"
)
# The database's own answer: the grants a statement of this role would run with.
MAY_READ = (
    "SELECT has_table_privilege(CAST(:role AS name), "
    "to_regclass(format('%I.%I', coalesce(schema_name, 'public'), table_name)), 'SELECT') "
    "FROM metatables.sql_table_policy WHERE table_uid = CAST(:table_uid AS uuid)"
)


class PostgreSQLAccess(DatabaseAccess):
    incremental = True
    statement_lists = True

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

    def initialize(self, session, *, revisions=None):
        """What a deployment needs before the new release serves, and nothing more (ADR 0023).

        The first setup, and a deployment whose system migrations moved the
        catalog to new ``revisions``, run the full check: those migrations change
        catalog rows without the hooks that keep grants in step. A rotated
        DataSource password sets every login password again, and pending changes
        are applied. Grants changed outside MetaTables are the daily check's.
        """
        self.identity_secret()
        connection = session.connection()
        # Serialize with catalog mutations and caller admission. Refresh after
        # acquiring the singleton lock, even if the ORM had read it.
        with bootstrap_phase("security_lock_wait"):
            state = session.get(SQLSecurityState, 1, with_for_update=True, populate_existing=True)
        manifest = (state.manifest if state else None) or {}
        first = state is None or not state.ready or "roles" not in manifest
        migrated = revisions is not None and manifest.get("revisions") != sorted(revisions)
        rotated = manifest.get("credentials") != self.credential_revision()
        self._send(connection, self._owner_role_statements(connection))
        if state is None:
            state = SQLSecurityState(id=1, ready=True, pending=True, manifest={})
            session.add(state)
        state.ready = True
        session.flush()
        if first or migrated:
            sent = self.reconcile(session, inspect_objects=True, passwords=first or rotated, revisions=revisions)
            path = "full check after " + ("first setup" if first else "system migrations")
        else:
            sent = self._reset_passwords(session, state) if rotated else 0
            if state.pending:
                sent += self.reconcile(session)
            path = "setup only" + (", passwords set after rotation" if rotated else "")
        logger.info("Deployment security: %s, %s statements", path, sent)

    def check(self, session, *, revisions=None):
        """The full check: repair whatever differs from the plan, outside changes included (ADR 0023).

        Returns the number of statements sent; zero means nothing differed.
        """
        self.identity_secret()
        # The login probe only reads and opens a connection per login: run it
        # before taking the lock that makes caller admission wait.
        logins_valid = self.logins_valid(session)
        connection = session.connection()
        with bootstrap_phase("security_lock_wait"):
            state = session.get(SQLSecurityState, 1, with_for_update=True, populate_existing=True)
        manifest = (state.manifest if state else None) or {}
        first = state is None or not state.ready or "roles" not in manifest
        rotated = manifest.get("credentials") != self.credential_revision()
        connection.info[SENT] = 0
        try:
            self._send(connection, self._owner_role_statements(connection))
            if state is None:
                state = SQLSecurityState(id=1, ready=True, pending=True, manifest={})
                session.add(state)
            state.ready = True
            session.flush()
            self.reconcile(session, inspect_objects=True, passwords=first or rotated or not logins_valid,
                           revisions=revisions)
            return connection.info[SENT]
        finally:
            connection.info.pop(SENT, None)

    def _reset_passwords(self, session, state):
        """A rotated DataSource password changes every login's derived password."""
        connection = session.connection()
        manifest = state.manifest or {}
        logins = {name for name, definition in manifest.get("roles", {}).items() if definition.get("login")}
        statements, credentials = self._roles(connection, logins, logins, passwords=True)
        sent = self._send(connection, statements) + self._set_passwords(connection, credentials)
        state.manifest = {**manifest, "credentials": self.credential_revision()}
        session.flush()
        return sent

    def credential_revision(self):
        # A domain-separated checksum, never the database password or a login's
        # password. The value is private catalog evidence and is never logged.
        return sha256(self.password(self.role("deployment", "credentials")).encode()).hexdigest()

    def logins_valid(self, session):
        import psycopg

        from metatables.api.backend.backends.adapters.postgresql_connection import validate_login

        roles = [role for role, definition in self.plan(session)["roles"].items() if definition["login"]]
        logger.info("Checking fresh SQL login authentication for %s roles", len(roles))
        with bootstrap_phase("login_authentication_validation"):
            for role in roles:
                try:
                    validate_login(self.source.connection, role, self.password(role))
                except Exception as exc:
                    code = getattr(exc, "sqlstate", None)
                    if code in {"28P01", "28000", "53300"} or (
                        code is None and isinstance(exc, psycopg.OperationalError)
                    ):
                        # If all eight permitted sessions are busy, fall back to
                        # password/grant repair instead of failing solely for
                        # the additional authentication probe. libpq may omit
                        # SQLSTATE during connection/authentication failure;
                        # that ambiguity must also require repair, never skip it.
                        return False
                    # A network failure is not proof of permission drift.
                    raise SQLExecutionError(code="sql_identity_validation_unavailable") from exc
        return True

    def _send(self, connection, statements):
        """Send statements that return nothing in batches, one round trip each (MetaTables #66)."""
        for start in range(0, len(statements), STATEMENT_BATCH):
            connection.exec_driver_sql(";\n".join(statements[start:start + STATEMENT_BATCH]))
        return _counted(connection, len(statements))

    def _owner_role_statements(self, connection):
        """``mt_owner`` is a plain role this login belongs to; return only the changes it needs."""
        row = connection.execute(text(
            "SELECT current_user AS login, (SELECT jsonb_build_array("
            "rolsuper OR rolreplication OR rolbypassrls OR rolcreatedb, rolcreaterole, rolinherit, "
            "rolconnlimit, rolcanlogin)::text FROM pg_roles WHERE rolname = 'mt_owner') AS attributes, "
            "EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles p ON p.oid = m.roleid "
            "WHERE p.rolname = 'mt_owner' AND m.member = (SELECT oid FROM pg_roles WHERE rolname = current_user)"
            ") AS member, (SELECT has_schema_privilege(oid, 'CREATE WITH GRANT OPTION') FROM pg_namespace "
            "WHERE nspname = 'public') AS public_grantable, (SELECT count(DISTINCT acl.privilege_type) "
            "FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) acl JOIN pg_roles r ON r.oid = acl.grantee "
            "WHERE n.nspname = 'public' AND r.rolname = 'mt_owner' AND acl.privilege_type IN ('USAGE', 'CREATE')"
            ") AS public_privileges, EXISTS (SELECT 1 FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) acl "
            "WHERE n.nspname = 'metatables' AND acl.grantee = 0) AS catalog_public"
        )).one()
        statements = []
        attributes = json.loads(row.attributes) if row.attributes else None
        if attributes is None:
            statements.append('CREATE ROLE "mt_owner" NOLOGIN')
        elif attributes[0]:
            raise SQLExecutionError(code="sql_principal_permission_drift")
        if attributes is None or attributes[1] or not attributes[2] or attributes[3] != 8:
            statements.append('ALTER ROLE "mt_owner" NOCREATEROLE INHERIT CONNECTION LIMIT 8')
        if attributes is not None and attributes[4]:
            statements.append('ALTER ROLE "mt_owner" NOLOGIN')
        if not row.member:
            statements.append(f'GRANT "mt_owner" TO {quote(row.login)}')
        if row.public_grantable and row.public_privileges != 2:
            statements.append('GRANT USAGE, CREATE ON SCHEMA public TO "mt_owner"')
        if row.catalog_public:
            statements.append("REVOKE ALL ON SCHEMA metatables FROM PUBLIC")
        # The schemas of namespaces MetaTables created (ADR 0042): the owner creates in them.
        # The catalog has no ``container`` before the system migration that adds it.
        if connection.execute(text(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'metatables' "
            "AND table_name = 'namespace' AND column_name = 'container')"
        )).scalar():
            statements.extend(
                f'GRANT USAGE, CREATE ON SCHEMA {quote(schema)} TO "mt_owner"'
                for schema in connection.execute(text(
                    "SELECT s.name FROM metatables.namespace s JOIN pg_namespace n ON n.nspname = s.name "
                    "WHERE s.container = 'managed' AND (SELECT count(DISTINCT acl.privilege_type) "
                    "FROM aclexplode(n.nspacl) acl JOIN pg_roles r ON r.oid = acl.grantee "
                    "WHERE r.rolname = 'mt_owner' AND acl.privilege_type IN ('USAGE', 'CREATE')) <> 2 "
                    "ORDER BY s.name"
                )).scalars()
            )
        return statements

    def _roles(self, connection, names, logins, *, passwords):
        """Create missing roles and correct only differing attributes.

        Returns the statements and the login roles whose passwords must be set.
        """
        rows = {row.rolname: row for row in connection.execute(text(
            "SELECT rolname, rolsuper OR rolreplication OR rolbypassrls OR rolcreatedb AS elevated, "
            "rolcreaterole, rolinherit, rolconnlimit, rolcanlogin, rolvaliduntil = 'infinity' AS forever "
            "FROM pg_roles WHERE rolname = ANY(CAST(:names AS text[]))"
        ), {"names": sorted(names)}).all()}
        statements, credentials = [], []
        for name in sorted(names):
            row = rows.get(name)
            if row is None:
                statements.append(f"CREATE ROLE {quote(name)} NOLOGIN")
            elif row.elevated:
                raise SQLExecutionError(code="sql_principal_permission_drift")
            # Even NOSUPERUSER on an ordinary role requires superuser on PostgreSQL
            # 16+. Verify those attributes; only change attributes CREATEROLE owns.
            if row is None or row.rolcreaterole or not row.rolinherit or row.rolconnlimit != 8:
                statements.append(f"ALTER ROLE {quote(name)} NOCREATEROLE INHERIT CONNECTION LIMIT 8")
            if name in logins:
                if passwords or row is None or not row.rolcanlogin or not row.forever:
                    credentials.append(name)
            elif row is not None and row.rolcanlogin:
                statements.append(f"ALTER ROLE {quote(name)} NOLOGIN")
        return statements, credentials

    def _set_passwords(self, connection, names):
        # Parameterized one by one: a password never appears in statement text.
        for name in names:
            connection.execute(
                text(f"ALTER ROLE {quote(name)} LOGIN VALID UNTIL 'infinity' PASSWORD :password"),
                {"password": self.password(name)},
            )
        return _counted(connection, len(names))

    def owned_schemas(self, connection):
        return connection.exec_driver_sql(
            "SELECT nspname FROM pg_namespace WHERE " + MANAGED_SCHEMA.format(schema="nspname")
            + " AND " + OWNED.format(owner="nspowner")
        ).scalars().all()

    def secure_routines(self, connection, managed_roles):
        """Inspect only at initialization/schema changes/reconciliation.

        Covers the objects this login owns; other owners' objects are left to
        the database administrator. Reads the current ACLs and changes only
        what differs.
        """
        invoker = self.role("invoker", "routines")
        statements, _ = self._roles(connection, {invoker}, set(), passwords=False)
        schemas = MANAGED_SCHEMA.format(schema="n.nspname")
        missing_usage = connection.execute(text(
            "SELECT n.nspname FROM pg_namespace n WHERE " + schemas + " AND " + OWNED.format(owner="n.nspowner")
            + " AND n.nspname <> 'metatables' AND NOT EXISTS (SELECT 1 FROM aclexplode(n.nspacl) acl "
            "JOIN pg_roles r ON r.oid = acl.grantee WHERE r.rolname = :invoker AND acl.privilege_type = 'USAGE')"
        ), {"invoker": invoker}).scalars().all()
        for schema in missing_usage:
            statements.append(f"GRANT USAGE ON SCHEMA {quote(schema)} TO {quote(invoker)}")
        public_tables = connection.exec_driver_sql(
            "SELECT DISTINCT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "CROSS JOIN LATERAL aclexplode(c.relacl) acl WHERE acl.grantee=0 AND c.relkind IN ('r','p','v','m','f') AND "
            + schemas + " AND " + OWNED.format(owner="c.relowner")
        ).all()
        for schema, table in public_tables:
            statements.append(f"REVOKE ALL ON TABLE {quote(schema)}.{quote(table)} FROM PUBLIC")
        public_columns = connection.exec_driver_sql(
            "SELECT n.nspname, c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL aclexplode(a.attacl) acl "
            "WHERE acl.grantee=0 AND " + schemas + " AND " + OWNED.format(owner="c.relowner")
        ).all()
        for schema, table, column in public_columns:
            statements.append(f"REVOKE ALL ({quote(column)}) ON TABLE {quote(schema)}.{quote(table)} FROM PUBLIC")
        owners = set(connection.exec_driver_sql(
            "SELECT DISTINCT r.rolname FROM pg_proc p JOIN pg_roles r ON r.oid=p.proowner "
            "JOIN pg_namespace n ON n.oid=p.pronamespace WHERE " + schemas
            + " AND " + OWNED.format(owner="p.proowner")
        ).scalars().all()) | {"mt_owner", connection.exec_driver_sql("SELECT current_user").scalar()}
        # Defaults must be global; per-schema defaults cannot revoke a global grant.
        # Without a global function default, PUBLIC executes new functions.
        defaults = connection.execute(text(
            "SELECT r.rolname, NOT EXISTS (SELECT 1 FROM pg_default_acl d WHERE d.defaclrole = r.oid "
            "AND d.defaclnamespace = 0 AND d.defaclobjtype = 'f' AND NOT EXISTS ("
            "SELECT 1 FROM aclexplode(d.defaclacl) acl WHERE acl.grantee = 0)) AS functions, "
            "EXISTS (SELECT 1 FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) acl "
            "WHERE d.defaclrole = r.oid AND d.defaclnamespace = 0 AND d.defaclobjtype = 'r' AND acl.grantee = 0) AS tables "
            "FROM pg_roles r WHERE r.rolname = ANY(CAST(:owners AS text[]))"
        ), {"owners": sorted(owners)}).all()
        for owner, functions, tables in defaults:
            if functions:
                statements.append(f"ALTER DEFAULT PRIVILEGES FOR ROLE {quote(owner)} REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")
            if tables:
                statements.append(f"ALTER DEFAULT PRIVILEGES FOR ROLE {quote(owner)} REVOKE ALL ON TABLES FROM PUBLIC")
        existing = set(connection.execute(
            text("SELECT rolname FROM pg_roles WHERE rolname = ANY(CAST(:names AS text[]))"),
            {"names": sorted(set(managed_roles))},
        ).scalars().all())
        grantees = "PUBLIC, " + ", ".join(quote(role) for role in sorted(existing | {invoker}))
        # Restricted callers never execute routines with elevated owner privileges.
        routines = connection.execute(text(
            "SELECT n.nspname, p.proname, pg_get_function_identity_arguments(p.oid), p.prosecdef, "
            "p.proacl IS NULL OR EXISTS (SELECT 1 FROM aclexplode(p.proacl) acl LEFT JOIN pg_roles r "
            "ON r.oid = acl.grantee WHERE acl.grantee = 0 OR (r.rolname = ANY(CAST(:managed AS text[])) "
            "AND r.rolname <> :invoker)) AS exposed, EXISTS (SELECT 1 FROM aclexplode(p.proacl) acl "
            "JOIN pg_roles r ON r.oid = acl.grantee WHERE r.rolname = :invoker) AS executes "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE "
            + schemas + " AND " + OWNED.format(owner="p.proowner")
        ), {"managed": sorted(existing), "invoker": invoker}).all()
        for schema, name, arguments, elevated, exposed, executes in routines:
            target = f"{quote(schema)}.{quote(name)}({arguments})"
            allowed = schema != "metatables" and not elevated
            if exposed or (executes and not allowed):
                statements.append(f"REVOKE ALL ON ROUTINE {target} FROM {grantees}")
                executes = False
            if allowed and not executes:
                statements.append(f"GRANT EXECUTE ON ROUTINE {target} TO {quote(invoker)}")
        self._send(connection, statements)

    def inspect_tables(self, connection, tables, *, optional=()):
        """Inspect every table's policy in one query; write only owner or PUBLIC repairs."""
        if not tables:
            return {}
        requested = []
        for table in tables:
            schema = table.physical_schema or "public"
            if schema in {"metatables", "auto_ontology", "information_schema"} or schema.startswith(
                ("pg_", "_timescaledb_")
            ):
                raise SQLExecutionError(code="catalog_table_registration_denied")
            requested.append([schema, table.physical_table_name])
        rows = connection.execute(text(
            "WITH requested AS (SELECT value->>0 AS schema_name, value->>1 AS table_name, "
            "to_regclass(format('%I.%I', value->>0, value->>1)) AS oid "
            "FROM jsonb_array_elements(CAST(:relations AS jsonb))) "
            "SELECT q.schema_name, q.table_name, current_user AS login, c.relkind, "
            "pg_get_userbyid(c.relowner) AS owner, " + OWNED.format(owner="c.relowner") + " AS owned, "
            "EXISTS (SELECT 1 FROM aclexplode(c.relacl) acl WHERE acl.grantee = 0) AS public_grants, "
            "EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid WHERE t.tgrelid = c.oid "
            "AND NOT t.tgisinternal AND p.prosecdef) AS definer_trigger, "
            # Partition copies (conparentid) act on behalf of the top-level constraint;
            # a hypertable's own constraint stands for its chunks' copies.
            "(SELECT json_agg(json_build_array(n.nspname, s.relname, k.confdeltype, k.confupdtype)) "
            "FROM pg_constraint k JOIN pg_class s ON s.oid = k.conrelid JOIN pg_namespace n ON n.oid = s.relnamespace "
            "WHERE k.contype = 'f' AND k.conparentid = 0 AND k.confrelid = c.oid AND n.nspname !~ '^_timescaledb_' "
            "AND (k.confdeltype NOT IN ('a','r') OR k.confupdtype NOT IN ('a','r'))) AS cascades "
            "FROM requested q LEFT JOIN pg_class c ON c.oid = q.oid"
        ), {"relations": json.dumps(requested)}).all()
        found = {(row.schema_name, row.table_name): row for row in rows}
        hypertables = set()
        if self.source.class_type == "timescale_db" and any(
            table.management_mode == "platform_managed" for table in tables
        ):
            hypertables = self._hypertables(connection)
        statements, results = [], {}
        for table in tables:
            schema = table.physical_schema or "public"
            row = found.get((schema, table.physical_table_name))
            relation = f"{quote(schema)}.{quote(table.physical_table_name)}"
            if row is not None and row.relkind == "v":
                if table.table_contract.get("physical", {}).get("relation_kind", "table") != "view":
                    raise SQLExecutionError(code="relation_kind_mismatch")
                self.backend.tables.relations.validate_runtime_view(connection, schema, table.physical_table_name)
                writable = False
            else:
                if row is None or row.relkind not in {"r", "p"}:
                    if table.uid in optional:
                        continue
                    raise ordinary_table_required(table)
                if row.owned and row.public_grants:
                    statements.append(f"REVOKE ALL ON TABLE {relation} FROM PUBLIC")
                if table.management_mode == "platform_managed":
                    # Timescale runs policy jobs as the hypertable owner, which must log in (ADR 0015).
                    hypertable = (schema, table.physical_table_name) in hypertables
                    if row.owner != (row.login if hypertable else "mt_owner"):
                        statements.append(
                            f"ALTER TABLE {relation} OWNER TO {'CURRENT_USER' if hypertable else 'mt_owner'}"
                        )
                writable = not row.definer_trigger
            targets = {
                (target_schema, name, ACTIONS[delete], ACTIONS[update])
                for target_schema, name, delete, update in (row.cascades or [])
            } if row is not None else set()
            results[table.uid] = (writable, targets)
        self._send(connection, statements)
        return results

    def _hypertables(self, connection):
        if connection.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")).first() is None:
            return set()
        return {
            (schema, name) for schema, name in connection.execute(text(
                "SELECT hypertable_schema, hypertable_name FROM timescaledb_information.hypertables"
            )).all()
        }

    def object_fingerprint(self, connection):
        """What the routine sweep secures: owned schemas and routines, and PUBLIC grants.

        A change to any of them, such as a migration that adds a routine or grants
        to PUBLIC, makes the next reconciliation sweep them again.
        """
        schemas = MANAGED_SCHEMA.format(schema="n.nspname")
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
            "WHERE acl.grantee=0 AND " + schemas + " AND " + OWNED.format(owner="c.relowner") + ")"
            "))"
        )).scalar()

    def reconcile(self, session, *, inspect_objects=False, tables=None, full=None, passwords=False,
                  revisions=None):
        """``revisions``: the system migration heads a full check runs at, kept in the manifest."""
        state = session.get(SQLSecurityState, 1)
        if state is None or not state.ready:
            raise SQLExecutionError(code="sql_security_not_initialized")
        manifest = (state.manifest if state else None) or {}
        connection = session.connection()
        full = inspect_objects if full is None else full
        objects = self.object_fingerprint(connection)
        if full or manifest.get("objects") != objects:
            roles = set(self.plan(session)["roles"]) | set(manifest.get("roles", {}))
            with bootstrap_phase("security_routines_repair"):
                self.secure_routines(connection, roles)
        if inspect_objects:
            with bootstrap_phase("security_policy_validation"):
                self.refresh_policies(session)
        elif tables:
            self.refresh_policies(
                session, tables=self.policy_scope(session, tables), required=tables
            )
        desired = self.plan(session)
        with bootstrap_phase("security_roles_and_grants"):
            sent = self.apply(session, desired, manifest, full=full, passwords=passwords)
        desired.update(objects=self.object_fingerprint(connection),
                       credentials=self.credential_revision() if full else manifest.get("credentials"))
        revisions = sorted(revisions) if revisions is not None else manifest.get("revisions")
        if revisions is not None:
            desired["revisions"] = revisions
        if retired := retired_roles(manifest, desired):
            desired["retired_roles"] = retired
        self.save_manifest(session, state, desired)
        return sent

    def drop_roles(self, connection, names):
        # The server records every object that needs a role, in all of its databases:
        # what the role owns and the grants it holds. Memberships go with the role.
        rows = connection.execute(text(
            "SELECT r.rolname, EXISTS (SELECT 1 FROM pg_shdepend d "
            "WHERE d.refclassid = CAST('pg_authid' AS regclass) AND d.refobjid = r.oid) AS needed "
            "FROM pg_roles r WHERE r.rolname = ANY(CAST(:names AS text[])) ORDER BY r.rolname"
        ), {"names": names}).all()
        dropped = [row.rolname for row in rows if not row.needed]
        self._send(connection, [f"DROP ROLE {quote(name)}" for name in dropped])
        return dropped, [row.rolname for row in rows if row.needed]

    def apply(self, session, desired, previous, *, full=True, passwords=False):
        connection = session.connection()
        connection.engine.hide_parameters = True
        invoker = self.role("invoker", "routines")
        database = connection.exec_driver_sql("SELECT current_database()").scalar()
        changes = None if full else manifest_changes(previous, desired)
        if changes is None:
            before = previous.get("roles") if isinstance(previous, dict) else None
            names = set(desired["roles"]) | set(before if isinstance(before, dict) else ()) | {invoker}
            return self._converge(connection, desired, names, passwords=passwords,
                                  database=database, invoker=invoker)
        # New, changed and retired roles are compared completely; the others
        # change only by the memberships and privileges that differ.
        rebuilt = changes.reset | changes.retired
        sent = self._converge(connection, desired, rebuilt, passwords=True,
                              database=database, invoker=invoker) if rebuilt else 0
        statements = [f"REVOKE {quote(parent)} FROM {quote(member)}"
                      for member, parent in changes.revoke_memberships]
        for name, schema, table, _ in changes.revoke_privileges:
            relation = f"{quote(schema)}.{quote(table)}"
            # A dropped table took its grants with it.
            if connection.execute(text("SELECT to_regclass(:relation) IS NOT NULL"), {"relation": relation}).scalar():
                statements.append(f"REVOKE ALL ON TABLE {relation} FROM {quote(name)}")
        for name, schema in changes.revoke_schemas:
            if connection.execute(text("SELECT to_regnamespace(:schema) IS NOT NULL"), {"schema": quote(schema)}).scalar():
                statements.append(f"REVOKE USAGE ON SCHEMA {quote(schema)} FROM {quote(name)}")
        statements += [f"GRANT {quote(parent)} TO {quote(member)}"
                       for member, parent in changes.grant_memberships if member not in rebuilt]
        for schema in sorted({schema for _, schema, _, _ in changes.grant_privileges} - {"metatables"}):
            statements.append(f"GRANT USAGE ON SCHEMA {quote(schema)} TO {quote(invoker)}")
        statements += self._grant_statements(row for row in changes.grant_privileges if row[0] not in rebuilt)
        return sent + self._send(connection, statements)

    def _grant_statements(self, privileges):
        statements = []
        for name, schema, table, write in privileges:
            statements.append(f"GRANT USAGE ON SCHEMA {quote(schema)} TO {quote(name)}")
            permissions = "SELECT, INSERT, UPDATE, DELETE" if write else "SELECT"
            statements.append(f"GRANT {permissions} ON TABLE {quote(schema)}.{quote(table)} TO {quote(name)}")
        return statements

    def _converge(self, connection, desired, names, *, passwords, database, invoker):
        """Make the named roles' actual grants equal the plan; send only the differences.

        One query reads what these roles hold: their attributes, memberships and
        grants on the database, on schemas and on relations this login owns or the
        plan names. TimescaleDB's internal schemas are never read: chunks inherit
        their hypertable's grants (MetaTables #66). Grants on objects owned by
        others are only added, never revoked; other owners' grants are theirs.
        """
        roles = desired["roles"]
        names = set(names)
        ensured = names & (set(roles) | {invoker})
        logins = {name for name in ensured if name in roles and roles[name]["login"]}
        role_statements, credentials = self._roles(connection, ensured, logins, passwords=passwords)
        privileges = [row for row in desired["privileges"] if row[0] in names]
        want = defaultdict(set)
        for name, schema, table, write in privileges:
            want[(name, "TABLE", schema, table)] |= set(WRITE if write else ("SELECT",))
            want[(name, "SCHEMA", schema, None)].add("USAGE")
        if invoker in names:
            schemas = set(self.owned_schemas(connection)) | {schema for _, schema, _, _ in desired["privileges"]}
            for schema in schemas - {"metatables"}:
                want[(invoker, "SCHEMA", schema, None)].add("USAGE")
        for login in logins:
            want[(login, "DATABASE", None, None)].add("CONNECT")
        memberships = {(member, parent) for member, parent in desired["memberships"] if member in names}
        memberships |= {(login, invoker) for login in logins}
        rows = connection.execute(text(STATE), {
            "roles": sorted(names),
            "relations": json.dumps(sorted({(schema, table) for _, schema, table, _ in privileges})),
        }).all()
        have, owned, members, columns, authority = defaultdict(set), {}, set(), [], set()
        for row in rows:
            if row.kind == "owner":
                raise SQLExecutionError(code="sql_principal_permission_drift")
            if row.kind == "member":
                members.add((row.role, row.object_name))
            elif row.kind == "column":
                columns.append(row)
            elif row.kind == "authority":
                authority.add((row.object_kind, row.schema_name))
            else:
                key = (row.role, row.object_kind, row.schema_name, row.object_name)
                have[key].add(row.privilege + ("*" if row.grantable else ""))
                owned[key] = row.owned
        # Schema usage and CONNECT are wanted only where this login may grant them;
        # elsewhere the database administrator decides (ADR 0007, amended 2026-10-02).
        for key in [key for key in want if key[1] in {"SCHEMA", "DATABASE"}]:
            if (key[1], key[2]) not in authority:
                del want[key]
        for key in owned:
            if key[1] == "DATABASE":
                owned[key] = ("DATABASE", None) in authority
        statements = [f"REVOKE {quote(parent)} FROM {quote(member)}" for member, parent in sorted(members - memberships)]
        statements += [f"GRANT {quote(parent)} TO {quote(member)}" for member, parent in sorted(memberships - members)]
        for key in sorted(set(have) | set(want), key=lambda key: tuple(part or "" for part in key)):
            role, kind, schema, name = key
            current, wanted = have.get(key, set()), want.get(key, set())
            if current == wanted:
                continue
            target = (quote(database) if kind == "DATABASE" else quote(schema) if kind == "SCHEMA"
                      else f"{quote(schema)}.{quote(name)}")
            missing = wanted - current
            if current - wanted and owned.get(key, True):
                statements.append(f"REVOKE ALL ON {kind} {target} FROM {quote(role)}")
                missing = wanted
            if missing:
                granted = ", ".join(privilege for privilege in ORDER if privilege in missing)
                statements.append(f"GRANT {granted} ON {kind} {target} TO {quote(role)}")
        for row in columns:
            if row.owned:
                statements.append(f"REVOKE ALL ({quote(row.privilege)}) ON TABLE "
                                  f"{quote(row.schema_name)}.{quote(row.object_name)} FROM {quote(row.role)}")
        sent = self._send(connection, role_statements) + self._set_passwords(connection, credentials)
        return sent + self._send(connection, statements)

    def guard_shared(self, session, actor, *, write):
        from metatables.contracts.transfer import remaining_seconds

        timeout = max(1, int(remaining_seconds() * 1000))
        with catalog_lock_wait() as wait:
            row = session.execute(
                text(GUARDED_ADMISSION.format(timeout=timeout)), {"user_uid": str(actor.user_uid)}
            ).first()
            if row is not None:
                wait.server_seconds = row.lock_seconds
        if row is None:
            return None, None
        principal = None if row.user_uid is None else PrincipalRow(
            row.teams, row.is_admin, row.credential_revision, row.branch_uid)
        return SecurityStateRow(row.ready, row.pending), principal

    def security_state(self, session):
        # The manifest loads only if a pending change needs the whole plan (#203).
        return session.get(SQLSecurityState, 1, options=[defer(SQLSecurityState.manifest)])

    def admitted_tables(self, state, role):
        return None, None  # The database's roles enforce access.

    def may_read(self, session, identity, table_uid):
        return session.execute(
            text(MAY_READ), {"role": identity.role, "table_uid": str(table_uid)}
        ).scalar() is True

    def reconcile_caller(self, session, state, principal):
        """Apply one caller's part of the plan as a catalog change is applied, reading and
        planning no one else's (#203).

        A role the caller belongs to that the manifest lacks is new and holds nothing: a
        grant that named it would have put it in the plan. The grants of its other roles
        are not the caller's, and stay as they are. A pending change, or a manifest no
        full check has written, still takes the whole plan.
        """
        roles, memberships = self.caller_plan(principal)
        logins = sorted(name for name, definition in roles.items() if definition["login"])
        session.flush()
        connection = session.connection()
        held = None if state.pending else connection.execute(
            text(CALLER_MANIFEST), {"names": sorted(roles), "logins": logins}).first()
        if held is None:
            return super().reconcile_caller(session, state, principal)
        previous = dict(roles=held.roles or {}, memberships=held.memberships or [], privileges=[])
        desired = dict(roles=roles, memberships=sorted(memberships), privileges=[])
        if previous["roles"] == roles and sorted(map(tuple, previous["memberships"])) == desired["memberships"]:
            return  # Only the caller's own facts changed.
        self.apply(session, desired, previous, full=False)
        connection.execute(text(STORE_CALLER), {
            "roles": json.dumps(roles), "logins": logins, "memberships": json.dumps(desired["memberships"])})
        session.expire(state, ["manifest"])

    @contextmanager
    def connection(self, identity, *, write, timeout):
        import psycopg
        from psycopg.pq import TransactionStatus

        from metatables.api.backend.backends.adapters.postgresql_connection import login_session
        from metatables.api.request_timing import database_statement

        @database_statement
        def begin(connection):
            # A reused connection keeps nothing: every use sets its own (ADR 0022).
            # The session is in autocommit, so this one round trip opens the use's
            # transaction and sets its mode, timeout and search path (MetaTables #115).
            connection.execute(
                f"BEGIN READ {'WRITE' if write else 'ONLY'}; "
                f"SET LOCAL statement_timeout = {int(timeout)}; "
                "SET LOCAL search_path = public, pg_catalog",
                prepare=False,
            )
            # psycopg opens no transaction of its own here: never run caller SQL outside one.
            if connection.info.transaction_status != TransactionStatus.INTRANS:
                raise RuntimeError("the session did not open its transaction")

        with login_session(
            self.source.connection, identity.role, identity.password, prepare=begin
        ) as connection:
            yield connection
            if connection.closed and not write:
                return
            try:
                commit_time(connection.commit)()
            except psycopg.OperationalError as exc:
                raise SQLExecutionError(
                    code="sql_write_outcome_unknown" if write else "compiled_sql_database_error"
                ) from exc

    def transaction_intact(self, connection, cursor):
        # The server reports both: the transaction status after the statement and the
        # command tag of what it ran. Neither depends on reading the SQL text.
        from psycopg.pq import TransactionStatus

        if connection.closed or connection.info.transaction_status != TransactionStatus.INTRANS:
            return False
        return (cursor.statusmessage or "").upper() not in TRANSACTION_CONTROL_TAGS

    def written_relations(self, connection):
        # The server's lock table, read before the commit releases the locks. Unprepared,
        # so psycopg's prepared-statement cache stays empty (see _reset_session).
        return frozenset(
            (schema, name)
            for schema, name in connection.execute(WRITTEN_RELATIONS, prepare=False).fetchall()
        )

    def submit(self, cursor, statement, parameters):
        # prepare=True forces extended protocol even when there are no parameters.
        cursor.execute(statement, parameters or None, prepare=True)

    def result_cursor(self, connection):
        from .streaming import StreamingCursor
        return StreamingCursor(connection)

    def finished(self, cursor):
        return cursor.finished()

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
