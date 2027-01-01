"""A migration declares the roles of its own branch's workloads (ADR 0029).

The declaration is the branch's whole set: every namespace it names gets a ``declared``
binding for the caller's branch, and every ``declared`` binding of that branch on a
namespace it no longer names is removed. Bindings a person made (``explicit``) and the
branch's ``owning`` binding on the namespaces it owns are never changed here. Nothing else
is: the access routes still refuse every workload.
"""
from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.access_roles import OWNER_ROLE, ROLE_RANK, ROLES, strongest
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError, namespace_name
from metatables.api.backend.domain.permission_rules import (
    TrustedActorFacts,
    allowing,
    is_workload,
    own_branch,
)
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import (
    OWNING,
    GrantRepository,
    owning_branch,
    principal_predicate,
)
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import Namespace, NamespaceGrant

DECLARABLE_ROLES = tuple(role for role in ROLES if role != OWNER_ROLE)


def declared_roles(value: Mapping[str, str]) -> dict[str, str]:
    """Namespace to role, by cleaned name; ``owner`` and unknown roles are refused."""
    roles: dict[str, str] = {}
    for name, role in value.items():
        if role not in DECLARABLE_ROLES:
            raise CatalogInvariantError(
                f"A branch is declared one of {', '.join(DECLARABLE_ROLES)}, never {role!r}.")
        key = namespace_name(name)
        if roles.get(key, role) != role:
            raise CatalogInvariantError(f"Namespace {key!r} is declared twice with different roles.")
        roles[key] = role
    return roles


def namespace_role(session: Session, actor: TrustedActorFacts, namespace_uid: UUID) -> str | None:
    """The strongest role the actor holds on the namespace through any of its bindings."""
    if actor.is_admin:
        return OWNER_ROLE
    return strongest(session.scalars(select(NamespaceGrant.access_level).where(
        NamespaceGrant.namespace_uid == namespace_uid, principal_predicate(NamespaceGrant, actor))))


def declare_branch_access(session: Session, actor: TrustedActorFacts, roles: Mapping[str, str]) -> dict:
    """Apply the caller's branch declaration; each namespace answers on its own."""
    roles = declared_roles(roles)
    branch = own_branch(actor) if is_workload(actor) else None
    if branch is None:
        # A person, or a workload with no branch, has no branch to declare for. Local runs
        # by a developer pass through here: nothing changes and nothing fails.
        return {"applied": False, "branch_uid": None, "reason": "caller_has_no_branch",
                "namespaces": [], "removed": []}
    lock_catalog(session)
    grants = GrantRepository(session)
    found = {row.name: row for row in session.scalars(select(Namespace).where(
        Namespace.data_source_uid == CatalogRepository(session).runtime_source_uid(),
        Namespace.name.in_(list(roles))))}
    existing = {grant.namespace_uid: grant for grant in session.scalars(select(NamespaceGrant).where(
        NamespaceGrant.principal_kind == "branch", NamespaceGrant.principal_uid == branch))}
    caller = str(actor.user_uid)
    results, kept = [], set()
    for name, role in sorted(roles.items()):
        namespace = found.get(name)
        row = {"namespace": name, "role": role, "status": "declared", "error": None}
        results.append(row)
        if namespace is None:
            row.update(status="refused", error={
                "code": "namespace_not_found",
                "detail": f"Namespace {name!r} does not exist. A table registered into it creates it."})
            continue
        kept.add(namespace.uid)
        binding = existing.get(namespace.uid)
        if binding is not None and binding.source == OWNING:
            # The branch owns this namespace: it keeps editor whatever it declares (#182).
            row.update(status="owned", role=binding.access_level)
            continue
        current = allowing(actor, lambda candidate, uid=namespace.uid: grants.may_access_namespace(
            namespace_uid=uid, actor=candidate, action="tables.create"))
        if current is None:
            owner = owning_branch(session, namespace.uid)
            row.update(status="refused", error={
                "code": "namespace_access_required",
                "detail": (f"Caller {caller} lacks tables.create on namespace {name!r}"
                           + (f", which branch {owner} owns. Declare roles only on your own namespaces, "
                              f"or ask an owner of {name!r} to share it with branch {branch}."
                              if owner is not None else
                              f". Ask an owner of the namespace to share it with branch {branch} "
                              "(principal kind 'branch').")),
                "action": "tables.create"})
            continue
        actor = current
        own = namespace_role(session, actor, namespace.uid)
        if own is None or ROLE_RANK[role] > ROLE_RANK[own]:
            row.update(status="refused", error={
                "code": "role_above_caller",
                "detail": f"Caller {caller} holds {own or 'no role'} on namespace {name!r} and cannot declare {role}."})
            continue
        if binding is not None and binding.source != "declared":
            # A person's binding for the branch wins; one principal holds one binding.
            row.update(status="explicit_binding_kept", role=binding.access_level)
            continue
        if binding is not None and binding.access_level == role:
            row["status"] = "unchanged"
            continue
        grants.set_namespace_grant(namespace_uid=namespace.uid, principal_kind="branch", principal_uid=branch,
                                   role=role, granted_by_user_uid=actor.user_uid, source="declared")
    removed = []
    names = {row.uid: row.name for row in session.scalars(select(Namespace).where(
        Namespace.uid.in_([uid for uid, grant in existing.items()
                           if grant.source == "declared" and uid not in kept])))}
    for uid, name in sorted(names.items(), key=lambda item: item[1]):
        grants.revoke_namespace_grant(namespace_uid=uid, principal_kind="branch", principal_uid=branch,
                                      actor_user_uid=actor.user_uid)
        removed.append(name)
    session.flush()
    return {"applied": True, "branch_uid": str(branch), "reason": None, "namespaces": results, "removed": removed}
