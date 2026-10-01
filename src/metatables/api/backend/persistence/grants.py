"""Application-owned grants, live namespace inheritance, and durable audit."""
from __future__ import annotations

from typing import Literal
from uuid import UUID

from sqlalchemy import and_, exists, false, func, or_, select
from sqlalchemy.orm import Session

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

PrincipalKind = Literal["user", "team"]


def principal_predicate(model, actor):
    return or_(
        and_(model.principal_kind == "user", model.principal_uid == actor.user_uid),
        and_(model.principal_kind == "team", model.principal_uid.in_(actor.active_team_uids)),
    )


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

    def _set(self, kind, uid, principal_kind, principal_uid, can_view, can_edit, granted_by_user_uid):
        if principal_kind not in ("user", "team") or not isinstance(principal_uid, UUID):
            raise CatalogInvariantError("Invalid grant principal")
        if type(can_view) is not bool or type(can_edit) is not bool or not can_view:
            raise CatalogInvariantError("A Reader or Writer grant is required; revoke empty grants")
        lock_catalog(self.session)
        self._target(kind, uid)
        model, target_column = self._model(kind)
        grant = self.session.scalar(select(model).where(target_column == uid,
            model.principal_kind == principal_kind, model.principal_uid == principal_uid).with_for_update())
        access = "writer" if can_edit else "reader"
        previous = grant.access_level if grant else None
        if grant is None:
            grant = model(**{target_column.key: uid}, principal_kind=principal_kind,
                          principal_uid=principal_uid, access_level=access, granted_by_user_uid=granted_by_user_uid)
            self.session.add(grant)
        elif previous != access:
            grant.access_level, grant.granted_by_user_uid = access, granted_by_user_uid
        if previous != access:
            self.session.add(GrantAudit(target_kind=kind, target_uid=uid, principal_kind=principal_kind,
                principal_uid=principal_uid, previous_access=previous, new_access=access, actor_user_uid=granted_by_user_uid))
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
        self.session.add(GrantAudit(target_kind=kind, target_uid=uid, principal_kind=principal_kind,
            principal_uid=principal_uid, previous_access=grant.access_level, new_access=None, actor_user_uid=actor_user_uid))
        self.session.delete(grant)
        self.session.flush()
        return True

    def set_table_grant(self, *, table_uid, principal_kind, principal_uid, can_view=True, can_edit=False, granted_by_user_uid=None):
        return self._set("table", table_uid, principal_kind, principal_uid, can_view, can_edit, granted_by_user_uid)

    def revoke_table_grant(self, *, table_uid, principal_kind, principal_uid, actor_user_uid=None):
        return self._revoke("table", table_uid, principal_kind, principal_uid, actor_user_uid)

    def set_namespace_grant(self, *, namespace_uid, principal_kind, principal_uid, can_view=True, can_edit=False, granted_by_user_uid=None):
        grant = self._set("namespace", namespace_uid, principal_kind, principal_uid, can_view, can_edit, granted_by_user_uid)
        return grant, self.session.scalar(select(func.count()).select_from(MetaTable).where(MetaTable.namespace_uid == namespace_uid))

    def revoke_namespace_grant(self, *, namespace_uid, principal_kind, principal_uid, actor_user_uid=None):
        return self._revoke("namespace", namespace_uid, principal_kind, principal_uid, actor_user_uid)

    @staticmethod
    def namespace_access_predicate(actor, *, edit=False):
        if not actor.user_active:
            return false()
        return exists(select(NamespaceGrant.uid).where(
            NamespaceGrant.namespace_uid == Namespace.uid,
            (NamespaceGrant.can_edit if edit else NamespaceGrant.can_view),
            principal_predicate(NamespaceGrant, actor)))

    @staticmethod
    def namespace_view_predicate(actor):
        return or_(GrantRepository.namespace_access_predicate(actor), exists(select(MetaTable.uid).where(
            MetaTable.namespace_uid == Namespace.uid, GrantRepository.table_access_predicate(actor))))

    def may_assign_namespace(self, *, namespace_uid, actor):
        return actor.user_active and (actor.is_admin or self.session.scalar(select(Namespace.uid).where(
            Namespace.uid == namespace_uid, self.namespace_access_predicate(actor, edit=True))) is not None)

    @staticmethod
    def table_access_predicate(actor: TrustedActorFacts, *, edit=False):
        if not actor.user_active:
            return false()
        direct = exists(select(MetaTableGrant.uid).where(
            MetaTableGrant.meta_table_uid == MetaTable.uid,
            (MetaTableGrant.can_edit if edit else MetaTableGrant.can_view),
            principal_predicate(MetaTableGrant, actor)))
        inherited = exists(select(NamespaceGrant.uid).where(
            NamespaceGrant.namespace_uid == MetaTable.namespace_uid,
            (NamespaceGrant.can_edit if edit else NamespaceGrant.can_view),
            principal_predicate(NamespaceGrant, actor)))
        return or_(direct, inherited)

    def may_access_table(self, *, table_uid, actor, edit=False):
        return self.session.scalar(select(MetaTable.uid).where(MetaTable.uid == table_uid,
            self.table_access_predicate(actor, edit=edit)).limit(1)) is not None

    def contributions(self, *, table, actor=None):
        direct = select(MetaTableGrant).where(MetaTableGrant.meta_table_uid == table.uid)
        inherited = select(NamespaceGrant).where(NamespaceGrant.namespace_uid == table.namespace_uid)
        if actor is not None:
            direct = direct.where(principal_predicate(MetaTableGrant, actor))
            inherited = inherited.where(principal_predicate(NamespaceGrant, actor))
        return [{"grant_uid": str(g.uid), "source": source, "namespace_uid": str(table.namespace_uid) if source == "namespace" else None,
                 "principal_kind": g.principal_kind, "principal_uid": str(g.principal_uid), "access_level": g.access_level}
                for source, query in (("direct", direct), ("namespace", inherited)) for g in self.session.scalars(query)]
