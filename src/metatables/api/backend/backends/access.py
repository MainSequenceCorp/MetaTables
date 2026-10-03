"""Catalog-to-database permission projection, independent of submitted SQL.

Role names and passwords are domain-separated. Passwords are derived from the
runtime DataSource's resolved platform Secret, never persisted in the catalog.
"""

import hmac
from dataclasses import dataclass, field
from hashlib import sha256

from sqlalchemy import select

from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.domain.data_source_rules import require_data_source_access
from metatables.api.backend.persistence.models import (
    DataSource,
    MetaTable,
    MetaTableGrant,
    Namespace,
    NamespaceGrant,
    SQLPrincipal,
    SQLSecurityState,
    SQLTablePolicy,
)


@dataclass(frozen=True)
class ExecutionIdentity:
    user_uid: object
    role: str
    password: str | None = field(repr=False)
    readable: frozenset[tuple[str, str]]
    writable: frozenset[tuple[str, str]]


class DatabaseAccess:
    """Backend facet for setup, mirroring and restricted session admission."""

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

    def initialize(self, session):
        raise NotImplementedError

    def complete(self, cursor):
        pass

    def result_cursor(self, connection):
        return connection.cursor()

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

    def relation_key(self, schema, table):
        return schema, table

    def refresh_policies(self, session):
        tables = list(
            session.scalars(
                select(MetaTable)
                .where(MetaTable.data_source_uid == self.source.uid)
                .execution_options(populate_existing=True)
            )
        )
        current = {t.uid for t in tables}
        for old in session.scalars(select(SQLTablePolicy)):
            if old.table_uid not in current:
                session.delete(old)
        for table in tables:
            if table.provisioning_status != "active":
                old = session.get(SQLTablePolicy, table.uid)
                if old:
                    session.delete(old)
                continue
            writable = self.validate_table(session.connection(), table)
            # The provider root is its Alembic version table.
            if (
                table.schema_management_mode == "alembic_managed"
                and table.alembic_version_meta_table_uid is None
            ):
                writable = False
            policy = session.get(SQLTablePolicy, table.uid)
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
                for schema, name, on_delete, on_update in sorted(
                    self.cascade_targets(session.connection(), table)
                )
            ]
        session.flush()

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

        def role(kind, uid, write=False, login=None):
            name = self.role(kind, uid, write)
            roles[name] = dict(login=str(login) if login else None, write=write)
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

        for grant in session.scalars(select(NamespaceGrant)):
            for write in (False, True):
                principal = role(grant.principal_kind, grant.principal_uid, write)
                namespace = role("namespace", grant.namespace_uid, write and grant.can_edit)
                memberships.add((principal, namespace))
        for table in tables.values():
            if table.namespace_uid:
                for write in (False, True):
                    privilege(role("namespace", table.namespace_uid, write), table, write)
        for grant in session.scalars(select(MetaTableGrant)):
            table = tables.get(grant.meta_table_uid)
            if table:
                for write in (False, True):
                    privilege(
                        role(grant.principal_kind, grant.principal_uid, write),
                        table,
                        write and grant.can_edit,
                    )
        for principal in session.scalars(select(SQLPrincipal)):
            for write in (False, True):
                login = role("login", principal.user_uid, write, login=principal.user_uid)
                memberships.add((login, role("user", principal.user_uid, write)))
                for team in principal.teams:
                    memberships.add((login, role("team", team, write)))
        cascades = {
            self.relation_key(p.schema_name or "main", p.table_name): {
                self.relation_key(t["schema"], t["table"]) for t in p.cascade_targets or ()
            }
            for p in policies.values()
        }
        privileges = restrict_cascading_writes(
            roles, memberships, privileges, cascades, key=self.relation_key
        )
        return dict(roles=roles, memberships=sorted(memberships), privileges=sorted(privileges))

    def reconcile(self, session, *, inspect_objects=False):
        state = session.get(SQLSecurityState, 1)
        if state is None or not state.ready:
            raise SQLExecutionError(code="sql_security_not_initialized")
        if inspect_objects:
            self.refresh_policies(session)
        desired = self.plan(session)
        self.apply(session, desired, state.manifest)
        state.manifest, state.pending = desired, False
        session.flush()

    def apply(self, session, desired, previous):
        raise NotImplementedError

    def admit(self, session, actor, *, write, reconcile=True):
        if not actor.user_active:
            raise SQLExecutionError(code="sql_caller_inactive")
        require_data_source_access(self.source, access='write' if write else 'read')
        state = session.get(SQLSecurityState, 1)
        if state is None or not state.ready:
            raise SQLExecutionError(code="sql_security_not_initialized")
        principal = session.get(SQLPrincipal, actor.user_uid)
        role = self.role("login", actor.user_uid, write)
        password = None if self.source.class_type == "sqlite" else self.password(role)
        revision = sha256(
            (
                self.password(self.role("login", actor.user_uid, True))
                if password
                else "sqlite-authorizer"
            ).encode()
        ).hexdigest()
        teams = sorted(str(t) for t in actor.active_team_uids)
        if not reconcile and (state.pending or principal is None or principal.teams != teams
                              or principal.credential_revision != revision):
            raise SQLExecutionError(code="sql_admission_refresh_required")
        if principal is None:
            principal = SQLPrincipal(
                user_uid=actor.user_uid, teams=teams, credential_revision=revision
            )
            session.add(principal)
            state.pending = True
        elif principal.teams != teams or principal.credential_revision != revision:
            principal.teams, principal.credential_revision = teams, revision
            state.pending = True
        session.flush()
        if state.pending:
            session.info["sql_admission_uncommitted"] = True
            self.reconcile(session)
        desired = state.manifest
        reachable = {role}
        while True:
            expanded = reachable | {
                parent for member, parent in desired.get("memberships", ()) if member in reachable
            }
            if expanded == reachable:
                break
            reachable = expanded
        readable = frozenset(
            (schema, table)
            for name, schema, table, _ in desired.get("privileges", ())
            if name in reachable
        )
        writable = frozenset(
            (schema, table)
            for name, schema, table, allowed in desired.get("privileges", ())
            if name in reachable and allowed
        )
        return ExecutionIdentity(actor.user_uid, role, password, readable, writable)

    def admit_relation_read(self, session, actor, table, *, external):
        from metatables.api.backend.persistence.grants import GrantRepository
        if not GrantRepository(session).may_access_table(table_uid=table.uid, actor=actor):
            raise SQLExecutionError(code="relation_read_denied")
        require_data_source_access(self.source, access="read")
        if table.data_source_uid != self.source.uid:
            raise SQLExecutionError(code="relation_source_mismatch")
        return None if external else self.admit_committed(session, actor, write=False)

    def admit_committed(self, session, actor, *, write):
        """Shared execution guard, exclusive reconciliation, then fresh admission.

        The guard lives until the caller transaction ends. Never upgrade it:
        release the read-only transaction before exclusive reconciliation.
        """
        from metatables.transfer_contract import remaining_seconds
        for _ in range(3):
            remaining_seconds()
            session.expire_all()
            self.backend.catalog.lock_shared(session, write=write)
            try:
                return self.admit(session, actor, write=write, reconcile=False)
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


def restrict_cascading_writes(roles, memberships, privileges, cascades, key=lambda *r: r):
    """Keep a write grant only while every login reaching it may write what its cascades modify.

    Databases run foreign-key actions as the table owner, so a cascade into a
    table the caller cannot write would bypass that table's grants (ADR 0007).
    Unregistered targets are writable by nobody. Revocations repeat until stable
    because a withdrawn grant can invalidate another table's cascade.
    """
    parents = {}
    for member, parent in memberships:
        parents.setdefault(member, set()).add(parent)
    reach = {}
    for login in (name for name, definition in roles.items() if definition["login"]):
        reached, frontier = {login}, [login]
        while frontier:
            for parent in parents.get(frontier.pop(), ()):
                if parent not in reached:
                    reached.add(parent)
                    frontier.append(parent)
        reach[login] = reached
    privileges = set(privileges)
    while True:
        writes = {}
        for name, schema, table, allowed in privileges:
            if allowed:
                writes.setdefault(name, set()).add(key(schema, table))
        effective = {
            login: set().union(*(writes.get(name, ()) for name in reached))
            for login, reached in reach.items()
        }
        denied = {
            entry
            for entry in privileges
            if entry[3]
            and any(
                entry[0] in reached
                and not cascades.get(key(*entry[1:3]), set()) <= effective[login]
                for login, reached in reach.items()
            )
        }
        if not denied:
            return privileges
        privileges = (privileges - denied) | {(*entry[:3], False) for entry in denied}


def install_session_security(session, resolver):
    """Attach the runtime resolver to a catalog unit of work, not to global auth."""
    session.info["sql_security_resolver"] = resolver


def _changed(session, *_):
    resolver = session.info.get("sql_security_resolver")
    relevant_types = (MetaTable, MetaTableGrant, Namespace, NamespaceGrant, DataSource)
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
                        .where(
                            MetaTable.data_source_uid == source_uid, MetaTable.namespace_uid == uid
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
                break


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
    if not session.info.pop("sql_security_changed", False):
        return
    session.info["sql_security_syncing"] = True
    try:
        backend = resolver()
        backend.catalog.lock(session)
        access = backend.access
        access.reconcile(session, inspect_objects=True)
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
    session.info.pop("sql_admission_uncommitted", None)
    if committed and access is not None:
        try:
            access.finish_pending(session.get_bind())
        except Exception as exc:
            raise SQLExecutionError(code="sql_permission_reconciliation_pending") from exc


event.listen(Session, "after_commit", _after_commit)
event.listen(Session, "after_transaction_end", _after_transaction_end)
