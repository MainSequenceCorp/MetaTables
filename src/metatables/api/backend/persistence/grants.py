"""Application-owned grants, live namespace inheritance, and durable audit."""
from __future__ import annotations

from collections import defaultdict
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, exists, false, func, or_, select, true
from sqlalchemy.orm import Session

from metatables.api.backend.domain.access_roles import ROLES, strongest
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import (
    GrantAudit,
    MetaTable,
    MetaTableGrant,
    Namespace,
    NamespaceGrant,
)

PrincipalKind = Literal["user", "team", "branch"]
PRINCIPAL_KINDS = ("user", "team", "branch")
# The binding of the branch that owns a namespace (ADR 0029, #182): its workloads hold
# ``editor`` because they own it. Nothing but ownership writes, changes or removes it.
OWNING = "owning"
OWNING_ROLE = "editor"
# The reason the history gives for both branches of a move (#190).
OWNERSHIP_MOVED = "ownership_moved"


def owning_branch(session: Session, namespace_uid) -> UUID | None:
    """The code repository branch that owns the namespace, or None."""
    return session.scalar(select(NamespaceGrant.principal_uid).where(
        NamespaceGrant.namespace_uid == namespace_uid, NamespaceGrant.source == OWNING))


def principal_predicate(model, actor):
    """SQL: the binding names the actor, one of its Teams, or its branch (ADR 0029). A
    workload's Teams never match (#182)."""
    clauses = [
        and_(model.principal_kind == "user", model.principal_uid == actor.user_uid),
        and_(model.principal_kind == "team", model.principal_uid.in_(actor.counted_team_uids)),
    ]
    branch = actor.branch_uid
    if branch is not None:
        clauses.append(and_(model.principal_kind == "branch", model.principal_uid == branch))
    return or_(*clauses)


class GrantRepository:
    """Internal mutations; HTTP operations recheck admission under the catalog lock."""
    def revoke_all_table_grants(self, table_uid, *, actor_user_uid):
        for grant in list(self.session.scalars(select(MetaTableGrant).where(MetaTableGrant.meta_table_uid == table_uid))):
            self.revoke_table_grant(table_uid=table_uid, principal_kind=grant.principal_kind,
                                   principal_uid=grant.principal_uid, actor_user_uid=actor_user_uid)

    def __init__(self, session: Session):
        self.session = session

    def _target(self, kind, uid):
        target = self.session.get(MetaTable if kind == "table" else Namespace, uid)
        if target is None:
            raise CatalogInvariantError("Resource does not exist in the catalog")
        return target

    def _set(self, kind, uid, principal_kind, principal_uid, role, granted_by_user_uid, source="explicit",
             reason="grant_change"):
        if principal_kind not in PRINCIPAL_KINDS or not isinstance(principal_uid, UUID):
            raise CatalogInvariantError("Invalid grant principal")
        if role not in ROLES:
            raise CatalogInvariantError(f"Unknown role {role!r}; revoke a binding instead of granting no role")
        lock_catalog(self.session)
        self._target(kind, uid)
        model, target_column = self._model(kind)
        grant = self.session.scalar(select(model).where(target_column == uid,
            model.principal_kind == principal_kind, model.principal_uid == principal_uid).with_for_update())
        previous = grant.access_level if grant else None
        if grant is None:
            grant = model(**{target_column.key: uid}, principal_kind=principal_kind,
                          principal_uid=principal_uid, access_level=role, granted_by_user_uid=granted_by_user_uid,
                          source=source)
            self.session.add(grant)
        elif grant.source == OWNING and source != OWNING:
            raise CatalogInvariantError("The branch that owns the namespace keeps editor; its binding cannot change.")
        elif previous != role or grant.source != source:
            # A person's change makes a declared binding explicit: finalization leaves it alone.
            grant.access_level, grant.granted_by_user_uid, grant.source = role, granted_by_user_uid, source
        # A branch that already held editor gains ownership with the same role: that is recorded too.
        if previous != role or reason == OWNERSHIP_MOVED:
            self.session.add(GrantAudit(target_kind=kind, target_uid=uid, principal_kind=principal_kind,
                principal_uid=principal_uid, previous_access=previous, new_access=role,
                actor_user_uid=granted_by_user_uid, reason=reason))
        self.session.flush()
        return grant

    @staticmethod
    def _model(kind):
        return (MetaTableGrant, MetaTableGrant.meta_table_uid) if kind == "table" else (NamespaceGrant, NamespaceGrant.namespace_uid)

    def _revoke(self, kind, uid, principal_kind, principal_uid, actor_user_uid):
        lock_catalog(self.session)
        self._target(kind, uid)
        model, target_column = self._model(kind)
        grant = self.session.scalar(select(model).where(target_column == uid,
            model.principal_kind == principal_kind, model.principal_uid == principal_uid).with_for_update())
        if grant is None:
            return False
        if grant.source == OWNING:
            raise CatalogInvariantError("The branch that owns the namespace keeps editor; its binding cannot be revoked.")
        self.session.add(GrantAudit(target_kind=kind, target_uid=uid, principal_kind=principal_kind,
            principal_uid=principal_uid, previous_access=grant.access_level, new_access=None, actor_user_uid=actor_user_uid))
        self.session.delete(grant)
        self.session.flush()
        return True

    def set_table_grant(self, *, table_uid, principal_kind, principal_uid, role, granted_by_user_uid=None,
                        source="explicit"):
        return self._set("table", table_uid, principal_kind, principal_uid, role, granted_by_user_uid, source)

    def revoke_table_grant(self, *, table_uid, principal_kind, principal_uid, actor_user_uid=None):
        return self._revoke("table", table_uid, principal_kind, principal_uid, actor_user_uid)

    def set_namespace_grant(self, *, namespace_uid, principal_kind, principal_uid, role, granted_by_user_uid=None,
                            source="explicit"):
        grant = self._set("namespace", namespace_uid, principal_kind, principal_uid, role, granted_by_user_uid, source)
        return grant, self.session.scalar(select(func.count()).select_from(MetaTable).where(
            MetaTable.namespace_uid == namespace_uid))

    def set_owning_branch(self, *, namespace_uid, branch_uid, granted_by_user_uid=None):
        """Record ``branch_uid`` as the namespace's owner. A binding the branch already has
        there becomes the owning one; a namespace has at most one owner."""
        lock_catalog(self.session)
        owner = owning_branch(self.session, namespace_uid)
        if owner is not None and owner != branch_uid:
            raise CatalogInvariantError("The namespace is already owned by another branch.")
        grant, _ = self.set_namespace_grant(namespace_uid=namespace_uid, principal_kind="branch",
                                            principal_uid=branch_uid, role=OWNING_ROLE,
                                            granted_by_user_uid=granted_by_user_uid, source=OWNING)
        return grant

    def move_ownership(self, *, namespace_uid, branch_uid, actor_user_uid):
        """Make ``branch_uid`` the namespace's owner; the branch that owned it loses its
        binding there (#190). A namespace with no owner gets one."""
        lock_catalog(self.session)
        owner = self.session.scalar(select(NamespaceGrant).where(
            NamespaceGrant.namespace_uid == namespace_uid, NamespaceGrant.source == OWNING).with_for_update())
        if owner is not None:
            if owner.principal_uid == branch_uid:
                return
            self.session.add(GrantAudit(target_kind="namespace", target_uid=namespace_uid, principal_kind="branch",
                principal_uid=owner.principal_uid, previous_access=owner.access_level, new_access=None,
                actor_user_uid=actor_user_uid, reason=OWNERSHIP_MOVED))
            self.session.delete(owner)
            self.session.flush()
        self._set("namespace", namespace_uid, "branch", branch_uid, OWNING_ROLE, actor_user_uid, OWNING,
                  reason=OWNERSHIP_MOVED)

    def revoke_namespace_grant(self, *, namespace_uid, principal_kind, principal_uid, actor_user_uid=None):
        return self._revoke("namespace", namespace_uid, principal_kind, principal_uid, actor_user_uid)

    @staticmethod
    def namespace_access_predicate(actor, action="namespaces.get"):
        """SQL over ``Namespace``: the actor holds ``action`` on it. Admins hold every action."""
        if not actor.user_active:
            return false()
        if actor.is_admin:
            return true()
        return exists(select(NamespaceGrant.uid).where(
            NamespaceGrant.namespace_uid == Namespace.uid,
            NamespaceGrant.allowing(action),
            principal_predicate(NamespaceGrant, actor)))

    @staticmethod
    def namespace_view_predicate(actor):
        return or_(GrantRepository.namespace_access_predicate(actor), exists(select(MetaTable.uid).where(
            MetaTable.namespace_uid == Namespace.uid, GrantRepository.table_access_predicate(actor))))

    def may_access_namespace(self, *, namespace_uid, actor, action):
        return self.session.scalar(select(Namespace.uid).where(
            Namespace.uid == namespace_uid, self.namespace_access_predicate(actor, action))) is not None

    @staticmethod
    def table_access_predicate(actor: TrustedActorFacts, action="tables.get"):
        """SQL over ``MetaTable``: the actor holds ``action`` on it, through a binding on the
        table or the table role of the same name from its namespace. Admins hold every action."""
        if not actor.user_active:
            return false()
        if actor.is_admin:
            return true()
        direct = exists(select(MetaTableGrant.uid).where(
            MetaTableGrant.meta_table_uid == MetaTable.uid,
            MetaTableGrant.allowing(action),
            principal_predicate(MetaTableGrant, actor)))
        inherited = exists(select(NamespaceGrant.uid).where(
            NamespaceGrant.namespace_uid == MetaTable.namespace_uid,
            NamespaceGrant.inherited_allowing(action),
            principal_predicate(NamespaceGrant, actor)))
        return or_(direct, inherited)

    def may_access_table(self, *, table_uid, actor, action="tables.get"):
        return self.session.scalar(select(MetaTable.uid).where(MetaTable.uid == table_uid,
            self.table_access_predicate(actor, action)).limit(1)) is not None

    def may_access_tables(self, *, table_uids, actor, action="tables.get"):
        """Whether the actor may ``action`` every table of ``table_uids``, with one query (MetaTables #167)."""
        uids = {UUID(str(uid)) for uid in table_uids}
        if not uids:
            return True
        return set(self.session.scalars(select(MetaTable.uid).where(
            MetaTable.uid.in_(uids), self.table_access_predicate(actor, action)))) == uids

    def table_role(self, *, table, actor):
        """The strongest role the actor holds on ``table``: ``owner`` for admins."""
        return self.table_roles(table_uids=[table.uid], actor=actor)[table.uid]

    def table_roles(self, *, table_uids, actor):
        """The strongest role the actor holds on each table, directly or through its namespace."""
        table_uids = list(table_uids)
        if actor.is_admin:
            return {uid: "owner" for uid in table_uids}
        held = defaultdict(list)
        if table_uids and actor.user_active:
            for uid, role in self.session.execute(
                    select(MetaTableGrant.meta_table_uid, MetaTableGrant.access_level).where(
                        MetaTableGrant.meta_table_uid.in_(table_uids), principal_predicate(MetaTableGrant, actor))):
                held[uid].append(role)
            for uid, role in self.session.execute(
                    select(MetaTable.uid, NamespaceGrant.access_level)
                    .join(NamespaceGrant, NamespaceGrant.namespace_uid == MetaTable.namespace_uid)
                    .where(MetaTable.uid.in_(table_uids), principal_predicate(NamespaceGrant, actor))):
                held[uid].append(role)
        return {uid: strongest(held.get(uid, ())) for uid in table_uids}

    def contributions(self, *, table, actor=None):
        direct = select(MetaTableGrant).where(MetaTableGrant.meta_table_uid == table.uid)
        inherited = select(NamespaceGrant).where(NamespaceGrant.namespace_uid == table.namespace_uid)
        if actor is not None:
            direct = direct.where(principal_predicate(MetaTableGrant, actor))
            inherited = inherited.where(principal_predicate(NamespaceGrant, actor))
        return [{"grant_uid": str(g.uid), "source": source, "namespace_uid": str(g.namespace_uid) if source == "namespace" else None,
                 "principal_kind": g.principal_kind, "principal_uid": str(g.principal_uid), "role": g.access_level,
                 "grant_source": g.source}
                for source, query in (("direct", direct), ("namespace", inherited)) for g in self.session.scalars(query)]
