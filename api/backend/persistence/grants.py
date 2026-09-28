"""Local MetaTable grant mutations and the scoped object predicate."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from sqlalchemy import and_, exists, false, or_, select
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import (
    MetaTable,
    MetaTableGrant,
    MetaTableInheritedGrant,
    Namespace,
    NamespaceGrant,
)

PrincipalKind = Literal["user", "team"]


class GrantRepository:
    """Internal catalog operations; callers own transactions and operation admission."""

    def __init__(self, session: Session):
        self.session = session

    def _scoped_table(
        self, *, table_uid: UUID, organization_uid: UUID, environment_uid: UUID
    ) -> MetaTable:
        table = self.session.get(MetaTable, table_uid)
        if (
            table is None
            or table.organization_uid != organization_uid
            or table.environment_uid != environment_uid
        ):
            raise CatalogInvariantError("MetaTable does not exist in the requested Environment")
        return table

    def set_table_grant(
        self,
        *,
        table_uid: UUID,
        organization_uid: UUID,
        environment_uid: UUID,
        principal_kind: PrincipalKind,
        principal_uid: UUID,
        can_view: bool,
        can_edit: bool,
        granted_by_user_uid: UUID | None = None,
    ) -> MetaTableGrant:
        if principal_kind not in ("user", "team"):
            raise CatalogInvariantError("Grant principal_kind must be user or team")
        if not isinstance(principal_uid, UUID):
            raise CatalogInvariantError("Grant principal_uid must be a UUID")
        if not isinstance(can_view, bool) or not isinstance(can_edit, bool):
            raise CatalogInvariantError("Grant permissions must be booleans")
        if can_edit and not can_view:
            raise CatalogInvariantError("An edit grant must include view")
        if not can_view:
            raise CatalogInvariantError("An empty grant must be revoked")
        lock_environment(self.session, environment_uid)
        self._scoped_table(
            table_uid=table_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
        )
        grant = self.session.scalar(
            select(MetaTableGrant)
            .where(
                MetaTableGrant.meta_table_uid == table_uid,
                MetaTableGrant.principal_kind == principal_kind,
                MetaTableGrant.principal_uid == principal_uid,
            )
            .with_for_update()
        )
        if grant is None:
            grant = MetaTableGrant(
                meta_table_uid=table_uid,
                principal_kind=principal_kind,
                principal_uid=principal_uid,
                can_view=can_view,
                can_edit=can_edit,
                granted_by_user_uid=granted_by_user_uid,
            )
            self.session.add(grant)
        else:
            grant.can_view = can_view
            grant.can_edit = can_edit
            grant.granted_by_user_uid = granted_by_user_uid
        self.session.flush()
        return grant

    def revoke_table_grant(
        self,
        *,
        table_uid: UUID,
        organization_uid: UUID,
        environment_uid: UUID,
        principal_kind: PrincipalKind,
        principal_uid: UUID,
    ) -> bool:
        if principal_kind not in ("user", "team") or not isinstance(principal_uid, UUID):
            raise CatalogInvariantError("Invalid grant principal")
        lock_environment(self.session, environment_uid)
        self._scoped_table(
            table_uid=table_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
        )
        grant = self.session.scalar(
            select(MetaTableGrant)
            .where(
                MetaTableGrant.meta_table_uid == table_uid,
                MetaTableGrant.principal_kind == principal_kind,
                MetaTableGrant.principal_uid == principal_uid,
            )
            .with_for_update()
        )
        if grant is None:
            return False
        self.session.delete(grant)
        self.session.flush()
        return True

    def _scoped_namespace(
        self, *, namespace_uid: UUID, organization_uid: UUID, environment_uid: UUID
    ) -> Namespace:
        namespace = self.session.get(Namespace, namespace_uid)
        if (
            namespace is None
            or namespace.organization_uid != organization_uid
            or namespace.environment_uid != environment_uid
        ):
            raise CatalogInvariantError("Namespace does not exist in the requested Environment")
        return namespace

    def set_namespace_grant(
        self,
        *,
        namespace_uid: UUID,
        organization_uid: UUID,
        environment_uid: UUID,
        principal_kind: PrincipalKind,
        principal_uid: UUID,
        can_view: bool,
        can_edit: bool,
        granted_by_user_uid: UUID | None = None,
    ) -> tuple[NamespaceGrant, int]:
        """Upsert a Namespace grant and apply it to every assigned table."""
        if principal_kind not in ("user", "team") or not isinstance(principal_uid, UUID):
            raise CatalogInvariantError("Invalid grant principal")
        if not isinstance(can_view, bool) or not isinstance(can_edit, bool):
            raise CatalogInvariantError("Grant permissions must be booleans")
        if can_edit and not can_view:
            raise CatalogInvariantError("An edit grant must include view")
        if not can_view:
            raise CatalogInvariantError("An empty grant must be revoked")
        lock_environment(self.session, environment_uid)
        self._scoped_namespace(
            namespace_uid=namespace_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
        )
        grant = self.session.scalar(
            select(NamespaceGrant)
            .where(
                NamespaceGrant.namespace_uid == namespace_uid,
                NamespaceGrant.principal_kind == principal_kind,
                NamespaceGrant.principal_uid == principal_uid,
            )
            .with_for_update()
        )
        if grant is None:
            grant = NamespaceGrant(
                namespace_uid=namespace_uid,
                principal_kind=principal_kind,
                principal_uid=principal_uid,
                can_view=can_view,
                can_edit=can_edit,
                granted_by_user_uid=granted_by_user_uid,
            )
            self.session.add(grant)
        else:
            grant.can_view = can_view
            grant.can_edit = can_edit
            grant.granted_by_user_uid = granted_by_user_uid
        self.session.flush()
        table_uids = self.session.scalars(
            select(MetaTable.uid).where(
                MetaTable.namespace_uid == namespace_uid,
                MetaTable.organization_uid == organization_uid,
                MetaTable.environment_uid == environment_uid,
            )
        ).all()
        for table_uid in table_uids:
            self._materialize_grant(table_uid=table_uid, grant=grant)
        self.session.flush()
        return grant, len(table_uids)

    def revoke_namespace_grant(
        self,
        *,
        namespace_uid: UUID,
        organization_uid: UUID,
        environment_uid: UUID,
        principal_kind: PrincipalKind,
        principal_uid: UUID,
    ) -> bool:
        """Stop future propagation; already copied table grants remain."""
        if principal_kind not in ("user", "team") or not isinstance(principal_uid, UUID):
            raise CatalogInvariantError("Invalid grant principal")
        lock_environment(self.session, environment_uid)
        self._scoped_namespace(
            namespace_uid=namespace_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
        )
        grant = self.session.scalar(
            select(NamespaceGrant)
            .where(
                NamespaceGrant.namespace_uid == namespace_uid,
                NamespaceGrant.principal_kind == principal_kind,
                NamespaceGrant.principal_uid == principal_uid,
            )
            .with_for_update()
        )
        if grant is None:
            return False
        self.session.delete(grant)
        self.session.flush()
        return True

    def _materialize_grant(self, *, table_uid: UUID, grant: NamespaceGrant) -> None:
        copied = self.session.scalar(
            select(MetaTableInheritedGrant)
            .where(
                MetaTableInheritedGrant.meta_table_uid == table_uid,
                MetaTableInheritedGrant.source_namespace_uid == grant.namespace_uid,
                MetaTableInheritedGrant.principal_kind == grant.principal_kind,
                MetaTableInheritedGrant.principal_uid == grant.principal_uid,
            )
            .with_for_update()
        )
        if copied is None:
            copied = MetaTableInheritedGrant(
                meta_table_uid=table_uid,
                source_namespace_uid=grant.namespace_uid,
                principal_kind=grant.principal_kind,
                principal_uid=grant.principal_uid,
            )
            self.session.add(copied)
        copied.can_view = grant.can_view
        copied.can_edit = grant.can_edit
        copied.granted_by_user_uid = grant.granted_by_user_uid
        self.session.flush()

    def apply_namespace_grants_to_table(
        self,
        *,
        table_uid: UUID,
        namespace_uid: UUID,
        organization_uid: UUID,
        environment_uid: UUID,
    ) -> int:
        """Apply current grants after assignment, retaining earlier copied grants."""
        lock_environment(self.session, environment_uid)
        table = self._scoped_table(
            table_uid=table_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
        )
        self._scoped_namespace(
            namespace_uid=namespace_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
        )
        if table.namespace_uid != namespace_uid:
            raise CatalogInvariantError("MetaTable is not assigned to this Namespace")
        grants = self.session.scalars(
            select(NamespaceGrant).where(NamespaceGrant.namespace_uid == namespace_uid)
        ).all()
        for grant in grants:
            self._materialize_grant(table_uid=table_uid, grant=grant)
        return len(grants)

    def propagate_namespace_grants(
        self, *, namespace_uid: UUID, organization_uid: UUID, environment_uid: UUID
    ) -> tuple[int, int]:
        """Return (table count, copied grant count) for explicit reapplication."""
        lock_environment(self.session, environment_uid)
        self._scoped_namespace(
            namespace_uid=namespace_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
        )
        table_uids = self.session.scalars(
            select(MetaTable.uid).where(
                MetaTable.namespace_uid == namespace_uid,
                MetaTable.organization_uid == organization_uid,
                MetaTable.environment_uid == environment_uid,
            )
        ).all()
        grants = self.session.scalars(
            select(NamespaceGrant).where(NamespaceGrant.namespace_uid == namespace_uid)
        ).all()
        for table_uid in table_uids:
            for grant in grants:
                self._materialize_grant(table_uid=table_uid, grant=grant)
        return len(table_uids), len(table_uids) * len(grants)

    @staticmethod
    def table_access_predicate(actor: TrustedActorFacts, *, edit: bool = False):
        """Composable SQL predicate for detail, list, count, and search queries."""
        if not actor.user_active:
            return false()

        def matching_principal(grant_model):
            return or_(
                and_(
                    grant_model.principal_kind == "user",
                    grant_model.principal_uid == actor.user_uid,
                ),
                *(
                    [
                        and_(
                            grant_model.principal_kind == "team",
                            grant_model.principal_uid.in_(actor.active_team_uids),
                        )
                    ]
                    if actor.active_team_uids
                    else []
                ),
            )

        matching_grants = []
        for grant_model in (MetaTableGrant, MetaTableInheritedGrant):
            permission_column = grant_model.can_edit if edit else grant_model.can_view
            matching_grants.append(
                exists(
                    select(grant_model.uid).where(
                        grant_model.meta_table_uid == MetaTable.uid,
                        permission_column.is_(True),
                        matching_principal(grant_model),
                    )
                )
            )
        return and_(
            MetaTable.organization_uid == actor.organization_uid,
            MetaTable.environment_uid == actor.environment_uid,
            or_(*matching_grants),
        )

    def may_access_table(
        self, *, table_uid: UUID, actor: TrustedActorFacts, edit: bool = False
    ) -> bool:
        """Default deny; actor facts must come from verified local admission."""
        return (
            self.session.scalar(
                select(MetaTable.uid)
                .where(
                    MetaTable.uid == table_uid,
                    self.table_access_predicate(actor, edit=edit),
                )
                .limit(1)
            )
            is not None
        )
