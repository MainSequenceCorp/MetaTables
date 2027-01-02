"""Access roles on namespaces and tables (ADR 0024), and application security administration."""
from hashlib import sha256
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import require_admin_actor, trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.backend.domain.access_roles import (
    CREATOR_MANAGER_ACTIONS,
    OWNER_ROLE,
    ROLE_RANK,
    catalog,
    role_actions,
    strongest,
)
from metatables.api.backend.domain.permission_rules import is_workload
from metatables.api.backend.integrations.platform_principals import (
    PrincipalUnavailable,
    caller_team_memberships,
    directory_candidates,
    granted_workload_candidates,
    search_principals,
    team_member_uids,
    validate_principal,
    workload_branch,
    workloads_managed_by_caller,
)
from metatables.api.backend.integrations.platform_principals import is_workload as is_workload_user
from metatables.api.backend.persistence.grants import (
    GrantRepository,
    owning_branch,
    principal_predicate,
)
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import (
    DataSource,
    GrantAudit,
    MetaTable,
    Namespace,
    NamespaceGrant,
    SQLSecurityState,
    SQLTablePolicy,
)

router = APIRouter(tags=["Security"])


@router.get("/security/database-permissions/")
def database_permission_status(actor=Depends(require_admin_actor), session: Session = Depends(catalog_session)):
    """Read durable permission/admission state without resolving Secrets or repairing grants."""
    source = session.scalar(select(DataSource).where(DataSource.is_runtime.__eq__(True)))
    if source is None:
        source = session.scalar(select(DataSource).where(DataSource.is_default.__eq__(True)))
    if source is None:
        raise HTTPException(503, "No runtime DataSource is registered.")
    state = session.get(SQLSecurityState, 1)
    policies = {policy.table_uid: policy for policy in session.scalars(select(SQLTablePolicy))}
    tables = session.scalars(select(MetaTable).where(MetaTable.data_source_uid == source.uid,
        MetaTable.provisioning_status == "active").order_by(MetaTable.physical_table_name, MetaTable.uid)).all()
    missing = sum(table.uid not in policies for table in tables)
    ready = bool(state and state.ready)
    pending = bool(state and state.pending)
    status = "repair_required" if not ready or missing else "pending" if pending else "ready"
    return dict(status=status, sql_enabled=ready, synchronization_pending=pending,
        data_source_uid=str(source.uid), data_source_name=source.display_name, engine=source.class_type,
        enforcement="sqlite_authorizer" if source.class_type == "sqlite" else "database_roles",
        last_check=state.last_check if state else None,
        active_tables=len(tables), covered_tables=len(tables) - missing, missing_policies=missing,
        tables=[dict(uid=str(table.uid), name=table.physical_table_name,
            schema=policies[table.uid].schema_name if table.uid in policies else table.physical_schema,
            policy_present=table.uid in policies,
            writes_supported=bool(table.uid in policies and policies[table.uid].writable)) for table in tables])


def security_check_starter():
    """Starts the daily security check Job (ADR 0023); tests replace it."""
    from metatables.api.backend.integrations.security_check_job import start_security_check_job
    return start_security_check_job


@router.post("/security/checks/")
def run_security_check_now(request: Request, response: Response, actor=Depends(require_admin_actor),
        session: Session = Depends(catalog_session), sources=Depends(data_source_provider),
        start_job=Depends(security_check_starter)):
    """Run the full security check now; caller SQL keeps running (ADR 0023).

    Hosted starts the daily check Job and answers 202; its outcome appears in the
    permission state when it finishes. Local runs the check in this request.
    """
    from metatables.api.backend.integrations.security_check_job import SecurityCheckUnavailable
    if not request.app.state.runtime.config.local_mode:
        try:
            started = start_job()
        except SecurityCheckUnavailable as exc:
            raise HTTPException(exc.status_code, exc.detail) from exc
        response.status_code = 202
        return {"status": "started", **started}
    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.operations.security_check import run_security_check
    backend = backend_for(sources.get(sources.default_uid()))
    try:
        record = run_security_check(session, backend.access, trigger="admin")
    except Exception as exc:
        raise HTTPException(503, "The security check failed; its error code is in the permission state.") from exc
    return {"status": "finished", "last_check": record}


KIND_OF = {"table": "table", "namespace": "namespace"}
SET_ACCESS = {"table": "tables.set_access", "namespace": "namespaces.set_access"}
GET_ACCESS = {"table": "tables.get_access", "namespace": "namespaces.get_access"}
SEE = {"table": "tables.get", "namespace": "namespaces.get"}


class PrincipalRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # A branch is named by its code repository branch UID (ADR 0029).
    principal_kind: Literal["user", "team", "branch"]
    principal_uid: UUID


class RoleGrant(PrincipalRef):
    role: Literal["metadata_viewer", "data_viewer", "data_writer", "editor", "owner"]


class AccessChanges(BaseModel):
    """Grants and revokes applied together, against the revision the caller read."""
    model_config = ConfigDict(extra="forbid")
    revision: str
    grant: list[RoleGrant] = Field(default_factory=list, max_length=500)
    revoke: list[PrincipalRef] = Field(default_factory=list, max_length=500)


class OwningBranch(BaseModel):
    """The branch that owns a namespace from now on, against the revision the caller read."""
    model_config = ConfigDict(extra="forbid")
    revision: str
    branch_uid: UUID


def managed_workloads(session, actor, workload_uids):
    """Which of ``workload_uids`` the caller manages, asked of the platform once per request.

    Workloads manage none.
    """
    if not actor.user_active or is_workload(actor):
        return frozenset()
    answers = session.info.setdefault("managed_workloads", {})
    missing = {uid for uid in workload_uids if uid not in answers}
    if missing:
        managed = workloads_managed_by_caller(missing)
        answers.update((uid, uid in managed) for uid in missing)
    return frozenset(uid for uid in workload_uids if answers[uid])


def creator_managed(session, actor, namespace):
    """Whether the caller manages the workload that created ``namespace`` (ADR 0024)."""
    creator = getattr(namespace, "created_by_workload_uid", None)
    return creator is not None and bool(managed_workloads(session, actor, (creator,)))


def visible_namespaces_predicate(session, actor):
    """SQL over ``Namespace``: the caller may see it through a role, as an admin, or as a
    manager of the workload that created it."""
    predicate = GrantRepository.namespace_view_predicate(actor)
    if actor.is_admin or not actor.user_active or is_workload(actor):
        return predicate
    creators = session.scalars(select(Namespace.created_by_workload_uid).where(
        Namespace.created_by_workload_uid.is_not(None), ~predicate).distinct()).all()
    managed = managed_workloads(session, actor, creators)
    return or_(predicate, Namespace.created_by_workload_uid.in_(managed)) if managed else predicate


def holds(session, actor, kind, uid, action):
    repo = GrantRepository(session)
    if kind == "table":
        return repo.may_access_table(table_uid=uid, actor=actor, action=action)
    if action.startswith("tables."):
        # A table action asked of a namespace: the table role its bindings give.
        return actor.is_admin or session.scalar(select(NamespaceGrant.uid).where(
            NamespaceGrant.namespace_uid == uid, NamespaceGrant.inherited_allowing(action),
            principal_predicate(NamespaceGrant, actor))) is not None
    return (repo.may_access_namespace(namespace_uid=uid, actor=actor, action=action)
            or action in CREATOR_MANAGER_ACTIONS and creator_managed(session, actor, session.get(Namespace, uid)))


def caller_role(session, actor, kind, row):
    repo = GrantRepository(session)
    if kind == "table":
        return repo.table_role(table=row, actor=actor)
    if actor.is_admin:
        return "owner"
    return strongest(session.scalars(select(NamespaceGrant.access_level).where(
        NamespaceGrant.namespace_uid == row.uid, principal_predicate(NamespaceGrant, actor))))


def authorize(session, actor, kind, uid, action=None):
    """The object, when the caller holds ``action`` on it (by default: may see it); else 404."""
    row = session.get(MetaTable if kind == "table" else Namespace, uid)
    if row is None:
        raise HTTPException(404, "Resource not found.")
    if action is None:
        visible = (GrantRepository(session).may_access_table(table_uid=uid, actor=actor) if kind == "table" else
                   holds(session, actor, kind, uid, SEE[kind]))
        if not visible:
            raise HTTPException(404, "Resource not found.")
    elif not holds(session, actor, kind, uid, action):
        raise HTTPException(404, "Resource not found.")
    return row


def grant_rows(session, kind, uid):
    model, column = GrantRepository._model(kind)
    return list(session.scalars(select(model).where(column == uid).order_by(model.principal_kind, model.principal_uid)))


def revision(rows):
    return sha256("\n".join(f"{g.uid}:{g.access_level}:{g.updated_at}" for g in rows).encode()).hexdigest()


def binding(g, source="direct"):
    return dict(uid=str(g.uid), source=source, grant_source=g.source,
                principal_kind=g.principal_kind, principal_uid=str(g.principal_uid),
                role=g.access_level, granted_by_user_uid=str(g.granted_by_user_uid) if g.granted_by_user_uid else None,
                created_at=g.created_at, updated_at=g.updated_at)


def me_document(session, actor, kind, row, managed=None):
    """The caller's role and actions on the object and where they come from.

    ``managed`` says whether the subject manages the namespace's creating workload; by
    default the caller's answer, which the platform gives only for the caller.
    """
    role = caller_role(session, actor, kind, row)
    sources = (GrantRepository(session).contributions(table=row, actor=actor) if kind == "table" else
               [binding(g, "direct") | {"grant_uid": str(g.uid)} for g in session.scalars(select(NamespaceGrant).where(
                   NamespaceGrant.namespace_uid == row.uid, principal_predicate(NamespaceGrant, actor)))])
    actions = list(role_actions(KIND_OF[kind], role)) if role else []
    if actor.is_admin:
        sources = [*sources, {"source": "admin", "role": "owner"}]
    if kind == "namespace" and (creator_managed(session, actor, row) if managed is None else managed):
        sources = [*sources, {"source": "manager", "role": None, "actions": list(CREATOR_MANAGER_ACTIONS),
                              "workload_user_uid": str(row.created_by_workload_uid)}]
        actions += [action for action in CREATOR_MANAGER_ACTIONS if action not in actions]
    # The revision lets a workload's manager, who need not see every binding, change theirs.
    return dict(role=role, allowed_actions=actions, sources=sources, not_counted=not_counted(session, actor, kind, row),
                revision=revision(grant_rows(session, kind, row.uid)))


# Why ``explain`` and ``access/me`` list a Team binding as not counted (#182).
NOT_COUNTED_REASON = ("The caller is a workload: Team bindings give workloads no role. Grant the "
                      "workload's code repository branch instead (ADR 0029).")


def not_counted(session, actor, kind, row):
    """The Team bindings that would apply to a workload caller, which MetaTables does not
    count: Teams are for people and branches for workloads (#182)."""
    teams = actor.uncounted_team_uids
    if not teams:
        return []
    bound = ([g for g in GrantRepository(session).contributions(table=row) if g["principal_kind"] == "team"]
             if kind == "table" else [binding(g, "direct") | {"grant_uid": str(g.uid)} for g in grant_rows(
                 session, kind, row.uid) if g.principal_kind == "team"])
    return [g | {"reason": NOT_COUNTED_REASON} for g in bound if UUID(g["principal_uid"]) in teams]


def access_document(session, actor, kind, row):
    rows = grant_rows(session, kind, row.uid)
    inherited = []
    if kind == "table" and row.namespace_uid:
        inherited = [binding(g, "namespace") | {"namespace_uid": str(row.namespace_uid)}
                     for g in grant_rows(session, "namespace", row.namespace_uid)]
    can_manage = holds(session, actor, kind, row.uid, SET_ACCESS[kind])
    users, teams = directory_candidates() if can_manage else ([], [])
    named = {str(g.principal_uid) for g in rows if g.principal_kind == "user"}
    named.update(g["principal_uid"] for g in inherited if g["principal_kind"] == "user")
    users += granted_workload_candidates(sorted(named - {u["uid"] for u in users}))
    if can_manage and not actor.is_admin:
        # A non-admin grants roles only to Teams they belong to (ADR 0024).
        members = caller_team_memberships([t["uid"] for t in teams], actor.active_team_uids)
        teams = [t for t in teams if UUID(t["uid"]) in members]
    creator = getattr(row, "created_by_workload_uid", None) if kind == "namespace" else None
    return dict(kind=kind, uid=str(row.uid), revision=revision(rows), can_manage=can_manage,
                bindings=[binding(g) for g in rows], inherited=inherited, me=me_document(session, actor, kind, row),
                created_by_workload_uid=str(creator) if creator else None,
                candidate_users=users, candidate_teams=teams)


def apply_changes(session, actor, kind, uid, body: AccessChanges):
    if is_workload(actor):
        raise HTTPException(403, "Workloads never grant or revoke roles.")
    row = authorize(session, actor, kind, uid)
    grants = {(g.principal_kind, g.principal_uid): g.role for g in body.grant}
    revokes = {(r.principal_kind, r.principal_uid) for r in body.revoke}
    if len(grants) != len(body.grant) or len(revokes) != len(body.revoke) or grants.keys() & revokes:
        raise HTTPException(422, "Each principal appears once in one change.")
    owner = owning_branch(session, uid) if kind == "namespace" else None
    if owner is not None and ("branch", owner) in grants.keys() | revokes:
        # The application owns its namespace through its branch (#182).
        raise HTTPException(409, f"Branch {owner} owns this namespace and keeps editor; its binding cannot change. "
                                 "If the application moved to another branch, move the ownership there "
                                 "(Namespace.set_owning_branch).")
    manager = holds(session, actor, kind, uid, SET_ACCESS[kind])
    # The managers of a namespace's creating workload grant any role, owner included, to
    # people and Teams (ADR 0024).
    creator_manager = kind == "namespace" and creator_managed(session, actor, row)
    own_role = caller_role(session, actor, kind, row)
    own_rank = ROLE_RANK[own_role] if own_role else -1
    team_uids = [principal for principal_kind, principal in grants if principal_kind == "team"]
    my_teams = caller_team_memberships(team_uids, actor.active_team_uids) if team_uids and not actor.is_admin else frozenset()
    for (principal_kind, principal_uid), role in grants.items():
        if principal_kind == "branch":
            # Every workload of a branch shares the role, so only people who manage the
            # object's access grant it, never owner (ADR 0029). The platform cannot name a
            # branch for the caller yet, so its UID is taken as given.
            if role == OWNER_ROLE:
                raise HTTPException(422, "A branch is never granted owner.")
            if not manager:
                raise HTTPException(404, "Resource not found.")
            if ROLE_RANK[role] > own_rank and not creator_manager:
                raise HTTPException(403, "You can grant only roles whose actions you hold.")
            continue
        try:
            principal = validate_principal(principal_kind, principal_uid)
        except PrincipalUnavailable as exc:
            raise HTTPException(422, str(exc)) from exc
        workload = principal_kind == "user" and is_workload_user(principal)
        if workload and role == OWNER_ROLE:
            raise HTTPException(422, "A workload User is never granted owner.")
        if principal_kind == "team" and not actor.is_admin and principal_uid not in my_teams:
            raise HTTPException(403, "You grant roles only to Teams you belong to.")
        if ROLE_RANK[role] > own_rank and not creator_manager:
            raise HTTPException(403, "You can grant only roles whose actions you hold.")
        if not manager and not (workload and getattr(principal, "managed_by_caller", None) is True):
            # Without set_access, a caller grants only to a workload they manage, up to their own role.
            raise HTTPException(404, "Resource not found.")
    for principal_kind, principal_uid in revokes:
        if manager or (principal_kind, principal_uid) == ("user", actor.user_uid):
            continue
        if principal_kind == "branch":
            raise HTTPException(404, "Resource not found.")
        try:
            principal = validate_principal(principal_kind, principal_uid)
        except PrincipalUnavailable:
            raise HTTPException(404, "Resource not found.") from None
        if not (principal_kind == "user" and getattr(principal, "managed_by_caller", None) is True):
            raise HTTPException(404, "Resource not found.")
    lock_catalog(session)
    session.expire_all()
    rows = grant_rows(session, kind, uid)
    if revision(rows) != body.revision:
        raise HTTPException(409, "Access changed. Reload before saving.")
    repo = GrantRepository(session)
    for principal_kind, principal_uid in sorted(revokes, key=str):
        repo._revoke(kind, uid, principal_kind, principal_uid, actor.user_uid)
    for (principal_kind, principal_uid), role in sorted(grants.items(), key=str):
        repo._set(kind, uid, principal_kind, principal_uid, role, actor.user_uid)
    # The caller may have revoked their own binding: return this admitted result; later
    # requests are authorized again.
    result = access_document(session, actor, kind, row)
    session.commit()
    return result


def move_ownership(session, actor, uid, body: OwningBranch):
    """Make another branch the namespace's owner (ADR 0029, section 3d).

    Whoever decides the namespace's access may. The platform cannot name a branch for the
    caller, so its UID is taken as given, as in a grant; a wrong one is corrected by moving
    the ownership again.
    """
    if is_workload(actor):
        raise HTTPException(403, "Workloads never grant or revoke roles.")
    row = authorize(session, actor, "namespace", uid, SET_ACCESS["namespace"])
    lock_catalog(session)
    session.expire_all()
    if revision(grant_rows(session, "namespace", uid)) != body.revision:
        raise HTTPException(409, "Access changed. Reload before saving.")
    GrantRepository(session).move_ownership(namespace_uid=uid, branch_uid=body.branch_uid,
                                            actor_user_uid=actor.user_uid)
    result = access_document(session, actor, "namespace", row)
    session.commit()
    return result


def explain(session, actor, kind, row, user_uid, action):
    """Why ``user_uid`` can or cannot do ``action``: the bindings that apply to them."""
    from metatables.api.backend.domain.permission_rules import TrustedActorFacts
    if action not in role_actions(KIND_OF[kind], "owner"):
        raise HTTPException(422, f"{action!r} is not an action on a {kind}.")
    subject, unreadable = actor, []
    if user_uid not in (None, actor.user_uid):
        authorize(session, actor, kind, row.uid, GET_ACCESS[kind])
        try:
            principal = validate_principal("user", user_uid)
        except PrincipalUnavailable as exc:
            raise HTTPException(422, str(exc)) from exc
        branch = workload_branch(principal)
        bound = grant_rows(session, kind, row.uid)
        if kind == "table" and row.namespace_uid:
            bound += grant_rows(session, "namespace", row.namespace_uid)
        granted = sorted({g.principal_uid for g in bound if g.principal_kind == "team"}, key=str)
        # Another User's Teams follow the caller's directory: the members of each Team bound
        # here that the caller can see.
        members, unreadable = team_member_uids(granted)
        teams = frozenset(team for team, uids in members.items() if str(user_uid) in uids)
        workload = is_workload_user(principal)
        subject = TrustedActorFacts(user_uid=user_uid, user_active=True, active_team_uids=teams,
                                    check_workload=lambda: workload,
                                    check_branch=lambda _required=False: branch)
    # Whether another User manages the creating workload is not shown: the platform tells
    # only the caller which workloads they manage.
    me = me_document(session, subject, kind, row, managed=None if subject is actor else False)
    return {"user_uid": str(subject.user_uid), "action": action, "allowed": action in me["allowed_actions"],
            "role": me["role"], "sources": me["sources"], "not_counted": me["not_counted"],
            "unreadable_team_uids": [str(t) for t in unreadable],
            "admin_status": "not shown for other Users" if subject is not actor else bool(actor.is_admin),
            "manager_status": "not shown for other Users" if subject is not actor else any(
                source["source"] == "manager" for source in me["sources"])}


@router.get("/access/roles/")
def access_roles(actor=Depends(trusted_actor_facts)):
    """Object types, actions, roles and their texts (ADR 0024)."""
    return catalog()


@router.get("/meta-tables/{uid}/access/")
def table_access(uid: UUID, actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    return access_document(session, actor, "table", authorize(session, actor, "table", uid, "tables.get_access"))


@router.get("/namespaces/{uid}/access/")
def namespace_access(uid: UUID, actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    return access_document(session, actor, "namespace",
                           authorize(session, actor, "namespace", uid, "namespaces.get_access"))


@router.post("/meta-tables/{uid}/access/changes/")
def change_table_access(uid: UUID, body: AccessChanges, actor=Depends(trusted_actor_facts),
                        session: Session = Depends(catalog_session)):
    return apply_changes(session, actor, "table", uid, body)


@router.post("/namespaces/{uid}/access/changes/")
def change_namespace_access(uid: UUID, body: AccessChanges, actor=Depends(trusted_actor_facts),
                            session: Session = Depends(catalog_session)):
    return apply_changes(session, actor, "namespace", uid, body)


@router.post("/namespaces/{uid}/access/owning-branch/")
def set_owning_branch(uid: UUID, body: OwningBranch, actor=Depends(trusted_actor_facts),
                      session: Session = Depends(catalog_session)):
    """Move a namespace to the code repository branch that owns it from now on (ADR 0029).

    For an application that moved to another repository or branch. Its workloads hold
    ``editor`` there; the branch that owned the namespace loses its role on it.
    """
    return move_ownership(session, actor, uid, body)


@router.get("/meta-tables/{uid}/access/me/")
def table_access_me(uid: UUID, actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    return me_document(session, actor, "table", authorize(session, actor, "table", uid))


@router.get("/namespaces/{uid}/access/me/")
def namespace_access_me(uid: UUID, actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    return me_document(session, actor, "namespace", authorize(session, actor, "namespace", uid))


@router.get("/meta-tables/{uid}/access/explain/")
def explain_table_access(uid: UUID, action: str, user_uid: UUID | None = None, actor=Depends(trusted_actor_facts),
                         session: Session = Depends(catalog_session)):
    return explain(session, actor, "table", authorize(session, actor, "table", uid), user_uid, action)


@router.get("/namespaces/{uid}/access/explain/")
def explain_namespace_access(uid: UUID, action: str, user_uid: UUID | None = None,
                             actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    return explain(session, actor, "namespace", authorize(session, actor, "namespace", uid), user_uid, action)


@router.get("/meta-tables/{uid}/access-history/")
def table_access_history(uid: UUID, actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session), limit: int = Query(100, ge=1, le=500)):
    authorize(session, actor, "table", uid, "tables.get_access")
    return audit_rows(session, "table", uid, limit)


def audit_rows(session, kind, uid, limit):
    rows = session.scalars(select(GrantAudit).where(GrantAudit.target_kind == kind, GrantAudit.target_uid == uid)
                           .order_by(GrantAudit.created_at.desc(), GrantAudit.uid).limit(limit))
    return [dict(uid=str(g.uid), actor_user_uid=str(g.actor_user_uid) if g.actor_user_uid else None,
        principal_kind=g.principal_kind, principal_uid=str(g.principal_uid), previous_access=g.previous_access,
        new_access=g.new_access, created_at=g.created_at, reason=g.reason) for g in rows]


@router.get("/security/resources/")
def security_resources(actor=Depends(require_admin_actor), session: Session = Depends(catalog_session),
                       search: str = "", limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    def listing(model, column):
        return session.scalars(select(model).where(column.contains(search, autoescape=True)).order_by(column, model.uid).limit(limit).offset(offset))
    return {"tables": [{"uid": str(t.uid), "name": t.identifier or t.physical_table_name} for t in listing(MetaTable, MetaTable.physical_table_name)],
            "namespaces": [{"uid": str(n.uid), "name": n.name} for n in listing(Namespace, Namespace.name)]}


@router.get("/security/access-history/")
def security_history(uid: UUID, kind: str = Query(pattern="^(table|namespace)$"), actor=Depends(require_admin_actor),
                     session: Session = Depends(catalog_session), limit: int = Query(100, ge=1, le=500)):
    # No target lookup: history must remain accessible after resource deletion.
    return audit_rows(session, kind, uid, limit)


@router.get("/security/principals/")
def principal_search(search: str = Query(min_length=1, max_length=200), actor=Depends(trusted_actor_facts)):
    """People, workloads and Teams to share with, as the caller sees them in the platform directory."""
    try:
        users, teams = search_principals(search)
    except Exception as exc:
        raise HTTPException(503, "The platform directory is unavailable.") from exc
    return {"users": users, "teams": teams}
