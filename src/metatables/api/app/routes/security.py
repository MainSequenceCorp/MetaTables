"""Table-owned sharing and separate application security administration."""
from hashlib import sha256
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import require_admin_actor, trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.backend.integrations.platform_principals import (
    PrincipalUnavailable,
    directory_candidates,
    granted_workload_candidates,
    search_principals,
    team_member_uids,
    validate_principal,
)
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import (
    DataSource,
    GrantAudit,
    MetaTable,
    Namespace,
    SQLSecurityState,
    SQLTablePolicy,
)

router = APIRouter(tags=["Security"])


@router.get("/security/database-permissions/")
def database_permission_status(actor=Depends(require_admin_actor), session: Session = Depends(catalog_session)):
    """Read durable permission/admission state without resolving Secrets or repairing grants."""
    source = session.scalar(select(DataSource).where(DataSource.is_runtime.is_(True)))
    if source is None:
        source = session.scalar(select(DataSource).where(DataSource.is_default.is_(True)))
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


class Principals(BaseModel):
    model_config = ConfigDict(extra="forbid")
    users: list[UUID] = Field(default_factory=list, max_length=500)
    teams: list[UUID] = Field(default_factory=list, max_length=500)


class Assignments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: Principals
    edit: Principals


class SharingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assignments: Assignments
    revision: str


def authorize(session, actor, kind, uid, *, edit=False):
    repo = GrantRepository(session)
    row = session.get(MetaTable if kind == "table" else Namespace, uid)
    if row is None:
        raise HTTPException(404, "Resource not found.")
    if actor.is_admin:
        return row
    allowed = (repo.may_access_table(table_uid=uid, actor=actor, edit=edit) if kind == "table" else
        not edit and session.scalar(select(Namespace.uid).where(Namespace.uid == uid, repo.namespace_view_predicate(actor))) is not None)
    if not allowed:
        raise HTTPException(404, "Resource not found.")
    return row


def grant_rows(session, kind, uid):
    model, column = GrantRepository._model(kind)
    return list(session.scalars(select(model).where(column == uid).order_by(model.principal_kind, model.principal_uid)))


def revision(rows):
    return sha256("\n".join(f"{g.uid}:{g.access_level}:{g.updated_at}" for g in rows).encode()).hexdigest()


def may_edit(session, actor, kind, row):
    return actor.is_admin or kind == "table" and GrantRepository(session).may_access_table(
        table_uid=row.uid, actor=actor, edit=True)


def document(session, actor, kind, row):
    repo = GrantRepository(session)
    rows = grant_rows(session, kind, row.uid)
    assignments = {"view": {"users": [], "teams": []}, "edit": {"users": [], "teams": []}}
    for g in rows:
        assignments["view"][g.principal_kind + "s"].append(str(g.principal_uid))
        if g.can_edit:
            assignments["edit"][g.principal_kind + "s"].append(str(g.principal_uid))
    can_edit = may_edit(session, actor, kind, row)
    contributions = repo.contributions(table=row, actor=actor) if kind == "table" else []
    inherited = [g for g in repo.contributions(table=row) if g["source"] == "namespace"] if kind == "table" else []
    users, teams = directory_candidates()
    assigned = {str(g.principal_uid) for g in rows if g.principal_kind == "user"}
    assigned.update(g["principal_uid"] for g in inherited + contributions if g["principal_kind"] == "user")
    users += granted_workload_candidates(sorted(assigned - {u["uid"] for u in users}))
    if not can_edit:
        # Readers see the names of existing assignments, never unrelated sharing candidates,
        # plus the workloads they manage, which they may grant up to Reader.
        visible = {(g.principal_kind, str(g.principal_uid)) for g in rows}
        visible.update((g["principal_kind"], g["principal_uid"]) for g in inherited + contributions)
        users = [u for u in users if ("user", u["uid"]) in visible or kind == "table" and u.get("managed_by_caller")]
        teams = [t for t in teams if ("team", t["uid"]) in visible]
    return dict(assignments=assignments, revision=revision(rows), candidate_users=users, candidate_teams=teams,
        can_edit=bool(can_edit), effective_access="writer" if any(g["access_level"] == "writer" for g in contributions) else "reader" if contributions else None,
        contributions=contributions, inherited=inherited,
        grants=[dict(uid=str(g.uid), principal_kind=g.principal_kind, principal_uid=str(g.principal_uid), access_level=g.access_level,
                     granted_by_user_uid=str(g.granted_by_user_uid) if g.granted_by_user_uid else None, created_at=g.created_at, updated_at=g.updated_at) for g in rows])


def replace_grants(session, actor, kind, uid, body):
    # Directory checks cannot serve as proof of the acting caller's authority.
    row = authorize(session, actor, kind, uid)
    desired = {}
    for plural in ("users", "teams"):
        readers, writers = set(getattr(body.assignments.view, plural)), set(getattr(body.assignments.edit, plural))
        if not writers <= readers:
            raise HTTPException(422, "Writer includes Reader.")
        for principal in readers:
            desired[(plural[:-1], principal)] = "writer" if principal in writers else "reader"
    current = {(g.principal_kind, g.principal_uid): g.access_level for g in grant_rows(session, kind, uid)}
    changed = sorted((key for key in desired.keys() | current.keys() if desired.get(key) != current.get(key)), key=str)
    editor = may_edit(session, actor, kind, row)
    managed = True
    for principal_kind, principal_uid in changed:
        value = None
        if (principal_kind, principal_uid) in desired:
            try:
                value = validate_principal(principal_kind, principal_uid)
            except PrincipalUnavailable as exc:
                raise HTTPException(422, str(exc)) from exc
        elif not editor and principal_kind == "user":
            try:
                value = validate_principal(principal_kind, principal_uid)
            except PrincipalUnavailable:
                pass
        managed = managed and getattr(value, "managed_by_caller", None) is True
    if not editor:
        # ADR-0048 section 5: a workload's manager may grant it up to their own level on
        # the table, and lower or remove that grant. Every other change needs a Writer.
        if kind != "table" or not changed or not managed:
            raise HTTPException(404, "Resource not found.")
        if any(desired.get(key) == "writer" for key in changed):
            raise HTTPException(403, "A workload's manager can grant it only up to their own access, Reader.")
    lock_catalog(session)
    session.expire_all()
    row = authorize(session, actor, kind, uid, edit=editor)
    rows = grant_rows(session, kind, uid)
    if revision(rows) != body.revision:
        raise HTTPException(409, "Access changed. Reload before saving.")
    repo = GrantRepository(session)
    for g in rows:
        if (g.principal_kind, g.principal_uid) not in desired:
            repo._revoke(kind, uid, g.principal_kind, g.principal_uid, actor.user_uid)
    for (principal_kind, principal_uid), access in desired.items():
        repo._set(kind, uid, principal_kind, principal_uid, True, access == "writer", actor.user_uid)
    # The caller may revoke their own Writer grant; return the result of that
    # admitted transaction, but future requests must pass authorization again.
    result = document(session, actor, kind, row)
    session.commit()
    return result


@router.get("/meta-tables/{uid}/permissions")
def table_permissions(uid: UUID, actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    return document(session, actor, "table", authorize(session, actor, "table", uid))


@router.put("/meta-tables/{uid}/permissions")
def set_table_permissions(uid: UUID, body: SharingUpdate, actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    return replace_grants(session, actor, "table", uid, body)


@router.get("/namespaces/{uid}/permissions")
def namespace_permissions(uid: UUID, actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    return document(session, actor, "namespace", authorize(session, actor, "namespace", uid))


@router.put("/namespaces/{uid}/permissions")
def set_namespace_permissions(uid: UUID, body: SharingUpdate, actor=Depends(require_admin_actor), session: Session = Depends(catalog_session)):
    return replace_grants(session, actor, "namespace", uid, body)


@router.get("/meta-tables/{uid}/access-history/")
def table_access_history(uid: UUID, actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session), limit: int = Query(100, ge=1, le=500)):
    authorize(session, actor, "table", uid, edit=True)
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


class NamespaceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=255)


@router.post("/security/namespaces/", status_code=201)
def create_namespace(body: NamespaceInput, actor=Depends(require_admin_actor), session: Session = Depends(catalog_session)):
    row, _ = CatalogRepository(session).get_or_create_namespace(name=body.name)
    session.commit()
    return {"uid": str(row.uid), "name": row.name}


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


@router.get("/meta-tables/{uid}/effective-access/")
def effective_access(uid: UUID, user_uid: UUID | None = None, without_grant_uid: UUID | None = None,
                     actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    from metatables.api.backend.domain.permission_rules import TrustedActorFacts
    table = authorize(session, actor, "table", uid, edit=user_uid not in (None, actor.user_uid))
    subject, unreadable = actor, []
    if user_uid not in (None, actor.user_uid):
        try:
            validate_principal("user", user_uid)
        except PrincipalUnavailable as exc:
            raise HTTPException(422, str(exc)) from exc
        # Another User's Teams follow the caller's directory: the members of each Team
        # granted here that the caller can see (ADR-0048 section 7).
        granted = sorted({UUID(g["principal_uid"]) for g in GrantRepository(session).contributions(table=table)
                          if g["principal_kind"] == "team"}, key=str)
        members, unreadable = team_member_uids(granted)
        teams = frozenset(team for team, uids in members.items() if str(user_uid) in uids)
        subject = TrustedActorFacts(user_uid=user_uid, user_active=True, active_team_uids=teams)
    contributions = GrantRepository(session).contributions(table=table, actor=subject)
    remaining = [g for g in contributions if g['grant_uid'] != str(without_grant_uid)]
    def level(items):
        return 'writer' if any(g['access_level'] == 'writer' for g in items) else 'reader' if items else None
    return {"user_uid": str(subject.user_uid), "effective_access": level(contributions), "contributions": contributions,
            "without_grant_uid": str(without_grant_uid) if without_grant_uid else None,
            "unreadable_team_uids": [str(team) for team in unreadable],
            "remaining_access": level(remaining), "remaining_contributions": remaining}
