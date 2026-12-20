"""Add a table to namespaces and remove it from them (ADR 0028).

Adding table T to namespace N needs ``tables.update`` on T and ``tables.create`` on N.
Removing it needs ``tables.create`` on N: the check is on the namespace, so a role that
comes from one namespace never takes a table out of another.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogAccessError, CatalogInvariantError
from metatables.api.backend.domain.permission_rules import (
    TrustedActorFacts,
    allowing,
    editor_grantee,
)
from metatables.api.backend.operations.register_catalog import (
    admit_namespaces,
    declared_namespaces,
    namespace_owners,
)
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.memberships import add_membership, remove_membership
from metatables.api.backend.persistence.models import (
    MetaTable,
    MetaTableGrant,
    MetaTableNamespace,
    Namespace,
)


class LastNamespaceError(CatalogInvariantError):
    """Removing the table's last namespace would leave it to administrators only."""

    code = "last_namespace"


def _memberships(session: Session, table: MetaTable) -> dict[str, tuple[Namespace, MetaTableNamespace]]:
    return {namespace.name: (namespace, membership) for namespace, membership in session.execute(
        select(Namespace, MetaTableNamespace)
        .join(MetaTableNamespace, MetaTableNamespace.namespace_uid == Namespace.uid)
        .where(MetaTableNamespace.meta_table_uid == table.uid))}


def _require_table_update(session, actor, table) -> TrustedActorFacts:
    current = allowing(actor, lambda candidate: GrantRepository(session).may_access_table(
        table_uid=table.uid, actor=candidate, action="tables.update"))
    if current is None:
        caller = str(actor.user_uid)
        grantee, how, branch = editor_grantee(actor)
        raise CatalogAccessError(
            "table_access_required",
            f"Caller {caller} lacks tables.update on the table. Ask an owner of the table or of one "
            f"of its namespaces to grant {grantee} editor{how}.",
            caller_user_uid=caller, action="tables.update",
            **({"caller_branch_uid": str(branch)} if branch is not None else {}))
    return current


def _require_namespace_create(session, actor, namespace) -> TrustedActorFacts:
    current = allowing(actor, lambda candidate: GrantRepository(session).may_access_namespace(
        namespace_uid=namespace.uid, actor=candidate, action="tables.create"))
    if current is None:
        caller = str(actor.user_uid)
        grantee, how, branch = editor_grantee(actor)
        raise CatalogAccessError(
            "namespace_access_required",
            f"Caller {caller} lacks tables.create on namespace {namespace.name!r}. Ask an owner of "
            f"the namespace, or a manager of the workload that created it, to grant {grantee} editor "
            f"on it{how}.",
            caller_user_uid=caller, namespace=namespace.name, action="tables.create",
            owners=namespace_owners(session, namespace, actor),
            **({"caller_branch_uid": str(branch)} if branch is not None else {}))
    return current


def _check_last_namespace(session: Session, table: MetaTable) -> None:
    if session.scalar(select(MetaTableNamespace.namespace_uid).where(
            MetaTableNamespace.meta_table_uid == table.uid).limit(1)) is not None:
        return
    if session.scalar(select(MetaTableGrant.uid).where(
            MetaTableGrant.meta_table_uid == table.uid, MetaTableGrant.access_level == "owner").limit(1)) is None:
        raise LastNamespaceError(
            "A table leaves its last namespace only when it has a direct owner. Grant owner on the "
            "table first, or add it to another namespace.")


def change_table_namespaces(session: Session, actor: TrustedActorFacts, table: MetaTable, *,
                            add=(), remove=(), source: str = "manual",
                            create_missing: bool = False) -> dict[str, list[str]]:
    """Apply one set of additions and removals; returns the names that changed."""
    add, remove = declared_namespaces(list(add)), declared_namespaces(list(remove))
    if set(add) & set(remove):
        raise CatalogInvariantError("A namespace cannot be both added and removed")
    lock_catalog(session)
    current = _memberships(session, table)
    added, removed = [], []
    for name in remove:
        if name not in current:
            continue
        namespace, _membership = current[name]
        actor = _require_namespace_create(session, actor, namespace)
        removed.append(namespace)
    pending = [name for name in add if name not in current or (
        source == "declared" and current[name][1].source == "manual")]
    if pending:
        actor = _require_table_update(session, actor, table)
        new = [name for name in pending if name not in current]
        actor, namespaces = admit_namespaces(session, actor, new, create_missing=create_missing)
        for namespace in [*namespaces, *(current[name][0] for name in pending if name in current)]:
            if add_membership(session, table_uid=table.uid, namespace_uid=namespace.uid, source=source,
                              actor_user_uid=actor.user_uid):
                added.append(namespace.name)
    for namespace in removed:
        remove_membership(session, table_uid=table.uid, namespace_uid=namespace.uid,
                          actor_user_uid=actor.user_uid)
    if removed:
        _check_last_namespace(session, table)
    return {"added": added, "removed": [namespace.name for namespace in removed]}


def reconcile_declared_namespaces(session: Session, actor: TrustedActorFacts, table: MetaTable,
                                  names) -> dict[str, list[str]]:
    """Make the table's ``declared`` namespaces the ones its application's code declares.

    Missing ones are added, creating a namespace that does not exist; ``declared`` ones no
    longer listed are removed. A ``manual`` membership is never removed.
    """
    names = declared_namespaces(list(names))
    current = _memberships(session, table)
    stale = [name for name, (_namespace, membership) in current.items()
             if membership.source == "declared" and name not in names]
    return change_table_namespaces(session, actor, table, add=names, remove=stale,
                                   source="declared", create_missing=True)
