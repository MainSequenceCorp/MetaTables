"""Catalog-to-database permission projection, independent of submitted SQL.

Role names and passwords are domain-separated. Passwords are derived from the
runtime DataSource's resolved platform Secret, never persisted in the catalog.
"""

import hmac
import json
import logging
from dataclasses import dataclass, field
from hashlib import sha256
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import delete, select

from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.domain.data_source_rules import require_data_source_access
from metatables.api.backend.persistence.models import (
    DataSource,
    GrantAudit,
    MetaTable,
    MetaTableGrant,
    MetaTableNamespace,
    Namespace,
    NamespaceGrant,
    SQLPrincipal,
    SQLSecurityState,
    SQLTablePolicy,
)

# The one admin group role: Organization admins' login roles are its members (ADR 0024).
ADMINS = "admins"


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExecutionIdentity:
    """``readable`` and ``writable`` are the caller's tables where MetaTables itself needs
    them. They are None on PostgreSQL, whose roles alone enforce access (#203)."""

    user_uid: object
    role: str
    password: str | None = field(repr=False)
    readable: frozenset[tuple[str, str]] | None
    writable: frozenset[tuple[str, str]] | None


@dataclass(frozen=True)
class ManifestChanges:
    """The statements that move the database from one applied manifest to the next.

    ``reset`` roles are new or changed: each is rebuilt completely, so every one of
    its memberships and privileges is granted again. ``retired`` roles are rebuilt
    with nothing. Other roles change only by the memberships and privileges that
    differ.
    """

    reset: frozenset
    retired: frozenset
    revoke_memberships: tuple
    revoke_privileges: tuple
    revoke_schemas: tuple
    grant_memberships: tuple
    grant_privileges: tuple


def manifest_changes(previous, desired):
    """Diff two manifests; None when ``previous`` is not a complete applied manifest."""
    if not (
        isinstance(previous, dict)
        and isinstance(previous.get("roles"), dict)
        and isinstance(previous.get("memberships"), list)
        and isinstance(previous.get("privileges"), list)
    ):
        return None
    before, roles = previous["roles"], desired["roles"]
    reset = frozenset(name for name, definition in roles.items() if before.get(name) != definition)
    retired = frozenset(set(before) - set(roles))
    rebuilt = reset | retired
    old_memberships = {tuple(row) for row in previous["memberships"]}
    new_memberships = {tuple(row) for row in desired["memberships"]}
    old_privileges = {(n, s, t, bool(w)) for n, s, t, w in previous["privileges"]}
    new_privileges = {(n, s, t, bool(w)) for n, s, t, w in desired["privileges"]}
    revoke_privileges = tuple(sorted(
        row for row in old_privileges - new_privileges if row[0] not in rebuilt
    ))
    kept_schemas = {(name, schema) for name, schema, _, _ in new_privileges}
    return ManifestChanges(
        reset=reset,
        retired=retired,
        # Rebuilding a role already revokes every membership it holds.
        revoke_memberships=tuple(sorted(
            row for row in old_memberships - new_memberships if row[0] not in rebuilt
        )),
        revoke_privileges=revoke_privileges,
        revoke_schemas=tuple(sorted(
            {(name, schema) for name, schema, _, _ in revoke_privileges} - kept_schemas
        )),
        grant_memberships=tuple(sorted(
            row for row in new_memberships if row[0] in reset or row not in old_memberships
        )),
        grant_privileges=tuple(sorted(
            row for row in new_privileges if row[0] in reset or row not in old_privileges
        )),
    )


def granted_tables(manifest, role):
    """The (schema, table) pairs ``role`` may read and may write by an applied manifest."""
    reachable = {role}
    while True:
        expanded = reachable | {
            parent for member, parent in manifest.get("memberships", ()) if member in reachable
        }
        if expanded == reachable:
            break
        reachable = expanded
    held = [row for row in manifest.get("privileges", ()) if row[0] in reachable]
    return (frozenset((schema, table) for _, schema, table, _ in held),
            frozenset((schema, table) for _, schema, table, write in held if write))


def retired_roles(previous, desired):
    """Roles the plan no longer has. They hold nothing, and stay in the database until the
    daily check drops them (#204)."""
    return sorted((set(previous.get("roles", {})) | set(previous.get("retired_roles", ())))
                  - set(desired["roles"]))


class SecurityStateRow(NamedTuple):
    """The security state as ``guard_shared`` read it: compared, never changed."""

    ready: bool
    pending: bool


class PrincipalRow(NamedTuple):
    """The caller's principal as ``guard_shared`` read it: compared, never changed."""

    teams: list
    is_admin: bool
    credential_revision: str
    branch_uid: object = None


class DatabaseAccess:
    """Backend facet for setup, mirroring and restricted session admission."""

    # A catalog change applies only what it changed; the full sweep stays for
    # the first setup and the daily security check (ADRs 0007 and 0023).
    incremental = False
    # Whether callers have roles in the database; SQLite has none.
    database_roles = True

    def __init__(self, backend):
        self.backend = backend
        self.source = backend.source

    def role(self, kind, uid, write=False):
        key = f"{self.source.uid}:{kind}:{uid}:{int(write)}"
        return "mt_" + sha256(key.encode()).hexdigest()[:27]

    def identity_secret(self):
        secret = getattr(self.source.connection, "password", None)
        if not secret:
            raise SQLExecutionError(code="sql_identity_secret_required")
        return secret

    def password(self, role):
        return (
            "Mt7!"
            + hmac.new(
                self.identity_secret().encode(),
                f"metatables/sql-login/v1/{role}".encode(),
                "sha256",
            ).hexdigest()
        )

    def prerequisite_problems(self, connection):
        """Read-only reasons this login cannot secure the database; checked before setup."""
        return []

    def initialize(self, session, *, revisions=None):
        """Deployment setup; ``revisions`` are the system migration heads it runs at."""
        raise NotImplementedError

    def check(self, session, *, revisions=None):
        """The full check (ADR 0023): repair whatever differs from the plan.

        Where initialization already is a full check, repeat it. Returns the
        number of statements sent, or None where they are not counted.
        """
        self.backend.catalog.lock(session)
        self.initialize(session, revisions=revisions)

    def complete(self, cursor):
        pass

    # Statement lists run several caller statements in one API transaction (ADR 0026).
    # An engine opts in only when its driver reports whether that transaction survived.
    statement_lists = False

    def transaction_intact(self, connection, cursor):
        """Whether the API's transaction is still the open one after a caller statement.

        Read from the driver after the statement finished; never from the SQL text.
        """
        raise SQLExecutionError(code="compiled_sql_statement_list_unsupported")

    def written_relations(self, connection):
        """The relations a write transaction changed, as (schema, table), before it commits.

        Read from the driver or the server, never from the SQL text, so a statement's
        targets count with the tables its foreign keys' actions change; a table it could
        have changed but did not may also count. ``schema`` follows
        ``catalog.schema(...)``. None means this engine cannot tell, as MySQL and SQL
        Server cannot; the route then counts every table the caller may write
        (MetaTables #117, #141).
        """
        return None

    def result_cursor(self, connection):
        return connection.cursor()

    def finished(self, cursor):
        """Whether a read stopped at its row limit had already received its whole result.

        Must answer without waiting on the database. True lets the connection end its
        transaction normally instead of being cancelled (MetaTables #123).
        """
        return False

    def close_result(self, connection, cursor, *, incomplete=False):
        if incomplete:
            self.cancel(connection, cursor)
        cursor.close()

    def validate_table(self, connection, table):
        """Run only on registration/schema changes or explicit reconciliation."""
        raise NotImplementedError

    def cascade_targets(self, connection, table):
        """Foreign keys whose actions modify other rows when this table's rows are
        deleted or their keys updated, as (schema, table, on_delete, on_update)."""
        raise NotImplementedError

    def inspect_tables(self, connection, tables, *, optional=()):
        """Each table's (writable, cascade targets), keyed by UID; may repair owners or PUBLIC grants.

        A table whose UID is in ``optional`` is left out of the result, not refused,
        when its relation is not an ordinary table.
        """
        results = {}
        for table in tables:
            try:
                writable = self.validate_table(connection, table)
            except SQLExecutionError as exc:
                if exc.code != "ordinary_table_required":
                    raise
                if table.uid in optional:
                    continue
                raise ordinary_table_required(table) from None
            results[table.uid] = (writable, self.cascade_targets(connection, table))
        return results

    def refresh_policies(self, session, tables=None, *, required=None):
        """Inspect every table's policy, or only those of the table UIDs in ``tables``.

        ``required`` names the tables the change is about. Any other table is in
        scope only because a recorded cascade names a required one: when its
        relation is gone its policy stays as recorded, so a catalog row that
        outlived its table cannot block the tables around it (MetaTables #109).
        """
        query = (
            select(MetaTable)
            .where(MetaTable.data_source_uid == self.source.uid)
            .execution_options(populate_existing=True)
        )
        policies = select(SQLTablePolicy)
        if tables is not None:
            query = query.where(MetaTable.uid.in_(tables))
            policies = policies.where(SQLTablePolicy.table_uid.in_(tables))
        tables = list(session.scalars(query))
        current = {t.uid for t in tables}
        # Hold the loaded rows: the session's identity map keeps unmodified rows
        # only weakly, so looking each up again would cost a query per table.
        existing = {policy.table_uid: policy for policy in session.scalars(policies)}
        for uid, old in existing.items():
            if uid not in current:
                session.delete(old)
        inspected = self.inspect_tables(
            session.connection(), [t for t in tables if t.provisioning_status == "active"],
            optional=frozenset() if required is None else current - set(required),
        )
        for table in tables:
            if table.provisioning_status != "active":
                old = existing.get(table.uid)
                if old:
                    session.delete(old)
                continue
            if table.uid not in inspected:
                continue
            writable, targets = inspected[table.uid]
            # The provider root is its Alembic version table.
            if (
                table.schema_management_mode == "alembic_managed"
                and table.alembic_version_meta_table_uid is None
            ):
                writable = False
            policy = existing.get(table.uid)
            if policy is None:
                policy = SQLTablePolicy(table_uid=table.uid)
                session.add(policy)
            policy.schema_name = self.backend.catalog.registration_schema(
                self.source, table.physical_schema
            )
            policy.table_name, policy.writable = table.physical_table_name, writable
            # Recorded for every table: the impact pre-flight shows them to readers too.
            policy.cascade_targets = [
                dict(schema=schema, table=name, on_delete=on_delete, on_update=on_update)
                for schema, name, on_delete, on_update in sorted(targets)
            ]
        session.flush()

    def policy_scope(self, session, changed):
        """The tables whose policies a change to ``changed`` can affect.

        A policy records its table's cascade targets, the tables whose foreign keys
        act on its rows, so the scope adds the tables the changed ones reference and
        the tables whose recorded targets name them. Returns None, meaning every
        table, when a reference cannot be read.
        """
        import sqlalchemy as sa

        changed = set(changed)
        tables = {
            t.uid: t
            for t in session.scalars(
                select(MetaTable).where(MetaTable.data_source_uid == self.source.uid)
            )
        }

        def key(schema, name):
            # SQLite stores logical provider schemas such as public, but its
            # physical relations and cascade targets all live in main.
            return self.backend.catalog.schema(
                self.backend.catalog.registration_schema(self.source, schema)
            ), name

        by_name = {key(t.physical_schema, t.physical_table_name): uid for uid, t in tables.items()}
        names = {key(t.physical_schema, t.physical_table_name) for uid, t in tables.items() if uid in changed}
        names |= {
            (policy.schema_name, policy.table_name)
            for policy in session.scalars(
                select(SQLTablePolicy).where(SQLTablePolicy.table_uid.in_(changed))
            )
        }
        scope = set(changed)
        inspector = sa.inspect(session.connection())
        for uid in sorted(changed & set(tables), key=str):
            table = tables[uid]
            if table.provisioning_status != "active":
                continue
            try:
                references = inspector.get_foreign_keys(
                    table.physical_table_name,
                    schema=self.backend.catalog.schema(table.physical_schema),
                )
            except Exception:
                return None
            for reference in references:
                schema = reference.get("referred_schema") or table.physical_schema
                scope.add(by_name.get(key(schema, reference["referred_table"])))
        for policy in session.scalars(select(SQLTablePolicy)):
            if any(
                key(target.get("schema"), target.get("table")) in names
                for target in policy.cascade_targets or ()
            ):
                scope.add(policy.table_uid)
        scope.discard(None)
        return scope

    def plan(self, session):
        """Read only catalog facts. No submitted statement or physical inspection."""
        roles, memberships, privileges = {}, set(), set()
        policies = {p.table_uid: p for p in session.scalars(select(SQLTablePolicy))}
        tables = {
            t.uid: t
            for t in session.scalars(
                select(MetaTable)
                .where(MetaTable.data_source_uid == self.source.uid)
                .execution_options(populate_existing=True)
            )
        }

        def role(kind, uid, write=False):
            name = self.role(kind, uid, write)
            roles[name] = dict(login=None, write=write)
            return name

        def privilege(name, table, write):
            policy = policies.get(table.uid)
            if policy is None or table.provisioning_status != "active":
                return
            privileges.add(
                (
                    name,
                    policy.schema_name or "main",
                    policy.table_name,
                    bool(
                        write
                        and policy.writable
                        and self.source.storage_access_mode == "read_write"
                    ),
                )
            )

        # Roles map onto the two privilege sets (ADR 0024): data_viewer reads, data_writer
        # and above also write; metadata_viewer gives no database privilege.
        for grant in session.scalars(select(NamespaceGrant)):
            if not grant.inherits("tables.get_data"):
                continue
            for write in (False, True):
                principal = role(grant.principal_kind, grant.principal_uid, write)
                namespace = role("namespace", grant.namespace_uid, write and grant.inherits("tables.update_data"))
                memberships.add((principal, namespace))
        # A table is granted to the roles of every namespace it is in (ADR 0028).
        for membership in session.scalars(select(MetaTableNamespace)):
            table = tables.get(membership.meta_table_uid)
            if table is not None:
                for write in (False, True):
                    privilege(role("namespace", membership.namespace_uid, write), table, write)
        for table in tables.values():
            # Organization admins hold every table's data.
            for write in (False, True):
                privilege(role("admins", ADMINS, write), table, write)
        for grant in session.scalars(select(MetaTableGrant)):
            table = tables.get(grant.meta_table_uid)
            if table and grant.allows("tables.get_data"):
                for write in (False, True):
                    privilege(
                        role(grant.principal_kind, grant.principal_uid, write),
                        table,
                        write and grant.allows("tables.update_data"),
                    )
        for principal in session.scalars(select(SQLPrincipal)):
            caller_roles, caller_memberships = self.caller_plan(principal)
            roles.update(caller_roles)
            memberships |= caller_memberships
        return dict(roles=roles, memberships=sorted(memberships), privileges=sorted(privileges))

    def caller_plan(self, principal):
        """One stored caller's part of the plan: its logins, the roles they are members of,
        and those memberships. What the other roles may read is not the caller's."""
        roles, memberships = {}, set()

        def role(kind, uid, write, login=None):
            name = self.role(kind, uid, write)
            roles[name] = dict(login=str(login) if login else None, write=write)
            return name

        for write in (False, True):
            login = role("login", principal.user_uid, write, login=principal.user_uid)
            memberships.add((login, role("user", principal.user_uid, write)))
            # A login with a branch is a workload's: its Teams give it no role (#182),
            # including Teams stored before it was last admitted.
            for team in principal.teams if principal.branch_uid is None else ():
                memberships.add((login, role("team", team, write)))
            if principal.branch_uid is not None:
                # A workload's login is a member of its branch's role (ADR 0029).
                memberships.add((login, role("branch", principal.branch_uid, write)))
            if principal.is_admin:
                memberships.add((login, role("admins", ADMINS, write)))
        return roles, memberships

    def reconcile(self, session, *, inspect_objects=False, tables=None, full=None):
        """Mirror the catalog into database grants.

        ``inspect_objects`` inspects every policy and, by default, rebuilds every
        role, repairing grants changed outside MetaTables. A backend that has
        freshly verified native security may explicitly choose ``full=False``
        while retaining the fresh policy sweep.
        Otherwise only the policies ``tables`` can affect are inspected, and an
        incremental backend applies only the grants that changed.
        """
        state = session.get(SQLSecurityState, 1)
        if state is None or not state.ready:
            raise SQLExecutionError(code="sql_security_not_initialized")
        if inspect_objects:
            self.refresh_policies(session)
        elif tables:
            self.refresh_policies(
                session, tables=self.policy_scope(session, tables), required=tables
            )
        desired = self.plan(session)
        full = inspect_objects if full is None else full
        self.apply(session, desired, state.manifest, full=full)
        if self.database_roles and (retired := retired_roles(state.manifest or {}, desired)):
            desired["retired_roles"] = retired
        self.save_manifest(session, state, desired)

    def forget_callers(self, session, user_uids):
        """Delete stored callers in this transaction; the full check that follows in it
        takes everything their roles hold, and restores them if it fails (#204).

        A caller that comes back is stored and given its roles again, like a new one.
        """
        for start in range(0, len(user_uids), 500):
            session.execute(delete(SQLPrincipal).where(SQLPrincipal.user_uid.in_(user_uids[start:start + 500])))

    def past_roles(self, session):
        """Role names of everyone and every namespace the grant history names.

        They are computed, never found by their prefix: another runtime on the same
        database server names its roles the same way.
        """
        named = {("namespace" if kind == "ns" else kind, uid) for kind, uid in session.execute(
            select(GrantAudit.principal_kind, GrantAudit.principal_uid).distinct())}
        named |= {("namespace", uid) for uid in session.scalars(
            select(GrantAudit.target_uid).where(GrantAudit.target_kind == "namespace").distinct())}
        return {self.role(kind, uid, write) for kind, uid in named for write in (False, True)}

    def drop_retired_roles(self, session):
        """Drop the roles that left the plan; returns those dropped and those still needed.

        A role some object still depends on is kept, and tried again by the next check.
        """
        if not self.database_roles:
            return [], []
        self.backend.catalog.lock(session)
        state = session.get(SQLSecurityState, 1, populate_existing=True)
        if state is None or state.pending:
            session.rollback()
            return [], []
        manifest = state.manifest or {}
        planned = set(manifest.get("roles", {})) | set(self.plan(session)["roles"])
        retired = (set(manifest.get("retired_roles", ())) | self.past_roles(session)) - planned
        dropped, kept = self.drop_roles(session.connection(), sorted(retired)) if retired else ([], [])
        if kept != manifest.get("retired_roles", []):
            state.manifest = {key: value for key, value in manifest.items() if key != "retired_roles"} | (
                {"retired_roles": kept} if kept else {})
        session.commit()
        return dropped, kept

    def drop_roles(self, connection, names):
        """Drop those of the named roles that exist and nothing depends on; returns the
        names dropped and the names kept, both sorted."""
        raise NotImplementedError

    def save_manifest(self, session, state, desired):
        """Persist the complete backend manifest once, only if it changed."""
        # JSON loads arrays as lists, while plan() builds tuples. Compare the
        # persisted representation so equal grants do not rewrite security state.
        if json.dumps(state.manifest, sort_keys=True) != json.dumps(desired, sort_keys=True):
            state.manifest = desired
        if state.pending:
            state.pending = False
        session.flush()

    def reconcile_change(self, session, *, tables, full=False):
        """Reconcile one catalog unit of work just before it commits."""
        if full or not self.incremental:
            return self.reconcile(session, inspect_objects=True)
        return self.reconcile(session, tables=tables)

    def apply(self, session, desired, previous, *, full=True):
        raise NotImplementedError

    def security_state(self, session):
        """The security state an admission reads and may change."""
        return session.get(SQLSecurityState, 1)

    def admitted_tables(self, state, role):
        """The tables ``role`` may read and may write, for an ``ExecutionIdentity``."""
        return granted_tables(state.manifest, role)

    def may_read(self, session, identity, table_uid):
        """Whether an admitted caller may read a registered table."""
        policy = session.get(SQLTablePolicy, table_uid)
        return policy is not None and (policy.schema_name or "main", policy.table_name) in identity.readable

    def reconcile_caller(self, session, state, principal):
        """Apply one caller's stored facts, just added or changed, under the catalog lock."""
        state.pending = True
        session.flush()
        self.reconcile(session)

    def admit(self, session, actor, *, write, reconcile=True, rows=None):
        """``rows`` are the state and principal ``guard_shared`` already read for an
        admission that only compares (``reconcile=False``)."""
        if not actor.user_active:
            raise SQLExecutionError(code="sql_caller_inactive")
        require_data_source_access(self.source, access='write' if write else 'read')
        state = self.security_state(session) if rows is None else rows[0]
        if state is None or not state.ready:
            raise SQLExecutionError(code="sql_security_not_initialized")
        principal = session.get(SQLPrincipal, actor.user_uid) if rows is None else rows[1]
        role = self.role("login", actor.user_uid, write)
        password = None if self.source.class_type == "sqlite" else self.password(role)
        revision = sha256(
            (
                self.password(self.role("login", actor.user_uid, True))
                if password
                else "sqlite-authorizer"
            ).encode()
        ).hexdigest()
        from metatables.api.backend.domain.permission_rules import counted_teams
        # A workload's login is never a member of a Team's role (#182).
        teams = sorted(str(t) for t in actor.counted_team_uids)
        if actor.check_teams is not None and (principal is None or principal.teams != teams):
            # A login's stored teams change only from a fresh answer, so pods holding
            # answers of different ages cannot flip its database roles back and forth.
            teams = sorted(str(t) for t in counted_teams(actor, actor.check_teams(0)))
        # The platform signs admin status on every request; a demoted admin loses the admin
        # role at their next statement.
        admin = bool(actor.is_admin)
        # A workload's branch never changes. It is stored once known, so the daily check
        # rebuilds the login's branch membership, and never cleared: a pod that has not yet
        # seen a branch binding answers None and must not take the membership away.
        branch = actor.branch_uid
        branch = None if branch is None else UUID(str(branch))

        def stale(principal):
            stored = getattr(principal, "branch_uid", None)
            return (principal.teams != teams or principal.is_admin != admin
                    or principal.credential_revision != revision
                    or (branch is not None and (None if stored is None else UUID(str(stored))) != branch))

        if not reconcile and (state.pending or principal is None or stale(principal)):
            raise SQLExecutionError(code="sql_admission_refresh_required")
        changed = principal is None or stale(principal)
        if principal is None:
            principal = SQLPrincipal(
                user_uid=actor.user_uid, teams=teams, is_admin=admin, credential_revision=revision,
                branch_uid=branch,
            )
            session.add(principal)
        elif changed:
            principal.teams, principal.is_admin, principal.credential_revision = teams, admin, revision
            principal.branch_uid = branch or principal.branch_uid
        if changed or state.pending:
            session.info["sql_admission_uncommitted"] = True
        if changed:
            self.reconcile_caller(session, state, principal)
        elif state.pending:
            self.reconcile(session)
        return ExecutionIdentity(actor.user_uid, role, password, *self.admitted_tables(state, role))

    def admit_relation_read(self, session, actor, table, *, external):
        from metatables.api.backend.persistence.grants import GrantRepository
        if not GrantRepository(session).may_access_table(table_uid=table.uid, actor=actor, action="tables.get_data"):
            raise SQLExecutionError(code="relation_read_denied")
        require_data_source_access(self.source, access="read")
        if table.data_source_uid != self.source.uid:
            raise SQLExecutionError(code="relation_source_mismatch")
        return None if external else self.admit_committed(session, actor, write=False)

    def guard_shared(self, session, actor, *, write):
        """Take the shared execution guard.

        An engine that reads the security state and the caller's principal in the
        same round trip returns them as ``(SecurityStateRow, PrincipalRow)``, either
        of them None when its row is missing; ``admit`` then reads neither.
        """
        self.backend.catalog.lock_shared(session, write=write)
        return None

    def admit_committed(self, session, actor, *, write):
        """Shared execution guard, exclusive reconciliation, then fresh admission.

        The guard lives until the caller transaction ends. Never upgrade it:
        release the read-only transaction before exclusive reconciliation.
        """
        from metatables.api.backend.domain.permission_rules import current_team_facts
        from metatables.contracts.transfer import remaining_seconds
        actor = current_team_facts(actor, write=write)
        for _ in range(3):
            remaining_seconds()
            session.expire_all()
            rows = self.guard_shared(session, actor, write=write)
            try:
                return self.admit(session, actor, write=write, reconcile=False, rows=rows)
            except SQLExecutionError as exc:
                if exc.code != "sql_admission_refresh_required":
                    raise
            if session.new or session.dirty or session.deleted:
                raise SQLExecutionError(code="sql_admission_requires_clean_transaction")
            session.rollback()
            self.backend.catalog.lock(session)
            self.admit(session, actor, write=write)
            session.commit()
        raise SQLExecutionError(code="sql_permission_reconciliation_pending")


def referential_action(value):
    """Normalize engine spellings such as ``SET_NULL`` or ``SET NULL`` to ``set null``."""
    return str(value).strip().lower().replace("_", " ")


def install_session_security(session, resolver):
    """Attach the runtime resolver to a catalog unit of work, not to global auth."""
    session.info["sql_security_resolver"] = resolver


def ordinary_table_required(table):
    """The refusal of a relation that is missing or not a table, naming the MetaTable."""
    relation = ".".join(filter(None, (table.physical_schema, table.physical_table_name)))
    detail = f"MetaTable {table.uid} ({relation}) is missing or is not an ordinary table."
    logger.warning(detail)
    return SQLExecutionError(detail, code="ordinary_table_required")


def check_table_security_on_commit(session, table):
    """Finalization checks physical policies even when metadata needs no writes."""
    resolver = session.info.get("sql_security_resolver")
    if resolver is not None and table.data_source_uid == resolver().source.uid:
        session.info.setdefault("sql_security_tables", []).append(table)
        session.info["sql_security_changed"] = True


def _changed(session, *_):
    resolver = session.info.get("sql_security_resolver")
    relevant_types = (MetaTable, MetaTableGrant, MetaTableNamespace, Namespace, NamespaceGrant, DataSource)
    if resolver is None or not any(
        isinstance(row, relevant_types) for row in session.new | session.dirty | session.deleted
    ):
        return
    source_uid = resolver().source.uid

    def runtime_table(uid):
        table = session.get(MetaTable, uid)
        return table is not None and table.data_source_uid == source_uid

    with session.no_autoflush:
        for row in session.new | session.dirty | session.deleted:
            if isinstance(row, MetaTable) and row.data_source_uid == source_uid:
                # Rows, not UIDs: a new row has its UID only once it is flushed.
                session.info.setdefault("sql_security_tables", []).append(row)
            elif isinstance(row, DataSource) and (row.is_runtime or row.is_default):
                session.info["sql_security_full"] = True
            elif isinstance(row, MetaTableNamespace):
                # Joining or leaving a namespace changes who the database lets read the
                # table (ADR 0028); without this its privilege would outlive the membership.
                table = session.get(MetaTable, row.meta_table_uid)
                if table is not None and table.data_source_uid == source_uid:
                    session.info.setdefault("sql_security_tables", []).append(table)
                    session.info["sql_security_changed"] = True
                continue
            elif session.info.get("sql_security_changed"):
                continue
            relevant = (
                isinstance(row, MetaTable)
                and row.data_source_uid == source_uid
                or isinstance(row, MetaTableGrant)
                and runtime_table(row.meta_table_uid)
                or isinstance(row, DataSource)
                and (row.is_runtime or row.is_default)
            )
            if isinstance(row, (Namespace, NamespaceGrant)):
                uid = row.uid if isinstance(row, Namespace) else row.namespace_uid
                relevant = (
                    session.scalar(
                        select(MetaTable.uid)
                        .join(MetaTableNamespace, MetaTableNamespace.meta_table_uid == MetaTable.uid)
                        .where(
                            MetaTable.data_source_uid == source_uid,
                            MetaTableNamespace.namespace_uid == uid,
                        )
                        .limit(1)
                    )
                    is not None
                )
                state = session.get(SQLSecurityState, 1)
                if state and state.manifest:
                    access = resolver().access
                    relevant = relevant or any(
                        access.role("namespace", uid, write) in state.manifest.get("roles", {})
                        for write in (False, True)
                    )
            if relevant:
                session.info["sql_security_changed"] = True


def _before_commit(session):
    if session.in_nested_transaction():
        return
    resolver = session.info.get("sql_security_resolver")
    if (
        resolver is None
        or session.info.get("sql_security_syncing")
        or session.info.get("sql_security_maintenance")
    ):
        return
    session.flush()
    tables = {row.uid for row in session.info.pop("sql_security_tables", ())}
    full = session.info.pop("sql_security_full", False)
    if not session.info.pop("sql_security_changed", False):
        return
    session.info["sql_security_syncing"] = True
    try:
        backend = resolver()
        backend.catalog.lock(session)
        backend.access.reconcile_change(session, tables=tables, full=full)
    finally:
        session.info.pop("sql_security_syncing", None)


from sqlalchemy import event
from sqlalchemy.orm import Session

event.listen(Session, "before_flush", _changed)
event.listen(Session, "before_commit", _before_commit)


def _after_commit(session):
    if not session.in_nested_transaction():
        session.info["sql_commit_finished"] = True


def _after_transaction_end(session, transaction):
    if transaction.parent is not None:
        return
    committed = session.info.pop("sql_commit_finished", False)
    access = session.info.pop("sql_deferred_access", None)
    session.info.pop("sql_security_changed", None)
    session.info.pop("sql_security_tables", None)
    session.info.pop("sql_security_full", None)
    session.info.pop("sql_admission_uncommitted", None)
    if committed and access is not None:
        try:
            access.finish_pending(session.get_bind())
        except Exception as exc:
            raise SQLExecutionError(code="sql_permission_reconciliation_pending") from exc


event.listen(Session, "after_commit", _after_commit)
event.listen(Session, "after_transaction_end", _after_transaction_end)
