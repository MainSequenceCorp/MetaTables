"""Which branch owns each existing namespace (ADR 0029, #182).

A namespace created before branches owned namespaces has none. MetaTables' own
deployment finds it from who registered the namespace's tables: the distinct creators,
read from the platform one User at a time, keeping the workloads that have a branch and
ignoring people. Exactly one branch becomes the owner. None, several, or a failed read
leave the namespace as it is and are reported, never guessed. A resolved namespace is
not read again, so a deployment changes nothing once every namespace is resolved.
"""
from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select, true
from sqlalchemy.orm import Session

from metatables.api.backend.persistence.grants import OWNING, GrantRepository
from metatables.api.backend.persistence.models import (
    MetaTable,
    MetaTableNamespace,
    Namespace,
    NamespaceGrant,
)

# A User's identity as the platform records it: (is a workload, its branch or None).
Identity = Callable[[UUID], tuple[bool, UUID | None]]


def namespace_creators(session: Session, namespace: Namespace) -> list[UUID]:
    """Who registered the namespace's tables, and the workload that created it."""
    creators = set(session.scalars(select(MetaTable.created_by_user_uid).join(
        MetaTableNamespace, MetaTableNamespace.meta_table_uid == MetaTable.uid).where(
        MetaTableNamespace.namespace_uid == namespace.uid, MetaTable.created_by_user_uid.is_not(None))))
    if namespace.created_by_workload_uid is not None:
        creators.add(namespace.created_by_workload_uid)
    return sorted(creators, key=str)


def resolve_namespace_owners(session: Session, identity: Identity, *, apply: bool = True) -> dict:
    """Record the owning branch of each namespace that has none and resolves to exactly one.

    ``apply=False`` only reports, as the security check does. Returns how many namespaces
    are owned, those resolved now (``resolvable`` when only reporting), and those left
    unowned with the reason: ``platform_read_failed``, ``several_branches``,
    ``workloads_without_branch`` or ``no_workload`` (only people registered its tables).
    """
    owned = set(session.scalars(select(NamespaceGrant.namespace_uid).where(NamespaceGrant.source == OWNING)))
    known: dict[UUID, tuple[bool, UUID | None] | None] = {}
    resolved, unresolved = [], []
    for namespace in session.scalars(select(Namespace).where(Namespace.uid.not_in(owned) if owned else true())
                                     .order_by(Namespace.name)):
        branches, without_branch, failed = set(), [], []
        for uid in namespace_creators(session, namespace):
            if uid not in known:
                try:
                    known[uid] = identity(uid)
                except Exception:
                    known[uid] = None
            if known[uid] is None:
                failed.append(str(uid))
            elif known[uid][0] and known[uid][1] is not None:
                branches.add(known[uid][1])
            elif known[uid][0]:
                without_branch.append(str(uid))
        entry = {"namespace": namespace.name, "namespace_uid": str(namespace.uid)}
        if failed:
            unresolved.append(entry | {"reason": "platform_read_failed", "user_uids": failed})
        elif len(branches) == 1:
            (branch,) = branches
            if apply:
                GrantRepository(session).set_owning_branch(namespace_uid=namespace.uid, branch_uid=branch)
            resolved.append(entry | {"branch_uid": str(branch)})
        elif branches:
            unresolved.append(entry | {"reason": "several_branches",
                                       "branch_uids": sorted(str(branch) for branch in branches)})
        elif without_branch:
            # A workload with no branch, such as an external workload: never guessed.
            unresolved.append(entry | {"reason": "workloads_without_branch", "user_uids": without_branch})
        else:
            unresolved.append(entry | {"reason": "no_workload"})
    session.flush()
    return {"owned": len(owned) + (len(resolved) if apply else 0),
            "resolved" if apply else "resolvable": resolved, "unresolved": unresolved}
