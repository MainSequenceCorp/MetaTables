"""Namespace reads scoped by the same actor and object grants as table reads."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.security import creator_managed, visible_namespaces_predicate
from metatables.api.app.routes.table_response import project_table_response
from metatables.api.app.routes.update_crud import page_records
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError, namespace_name
from metatables.api.backend.domain.permission_rules import TrustedActorFacts, is_workload
from metatables.api.backend.operations.branch_access import declare_branch_access
from metatables.api.backend.operations.namespaces import (
    create_namespace as add_namespace,
)
from metatables.api.backend.operations.namespaces import ensure_container, namespace_owners
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import MetaTable, Namespace
from metatables.api.backend.persistence.table_body_filter import filter_visible_tables

router = APIRouter(prefix="/namespaces", tags=["Namespaces"])


class NamespaceRecord(BaseModel):
    uid: UUID
    data_source_uid: UUID  # A name is unique within its DataSource (ADR 0042).
    name: str
    description: str | None
    created_at: datetime
    relational_table_count: int
    time_index_table_count: int


class NamespacePage(BaseModel):
    count: int
    next: str | None
    previous: str | None
    results: list[NamespaceRecord]


def namespace_payloads(session, actor, rows):
    counts = {
        (uid, kind): count for uid, kind, count in session.execute(
            select(MetaTable.namespace_uid, MetaTable.kind, func.count())
            .where(MetaTable.namespace_uid.in_([row.uid for row in rows]),
                   GrantRepository.table_access_predicate(actor))
            .group_by(MetaTable.namespace_uid, MetaTable.kind)
        )
    } if rows else {}
    return [{
        "uid": str(row.uid), "data_source_uid": row.data_source_uid, "name": row.name,
        "description": row.description,
        "created_at": row.created_at,
        "relational_table_count": counts.get((row.uid, "relational"), 0),
        "time_index_table_count": counts.get((row.uid, "time_index"), 0),
    } for row in rows]


def visible_namespace(session, actor, uid):
    """The namespace, when the caller may see it: through a role, as an admin, or as a
    manager of the workload that created it (ADR 0024)."""
    row = session.get(Namespace, uid)
    if row is None or (session.scalar(select(Namespace.uid).where(
            Namespace.uid == uid, GrantRepository.namespace_view_predicate(actor))) is None
            and not creator_managed(session, actor, row)):
        raise HTTPException(404, "Namespace not found.")
    return row


@router.get("", response_model=NamespacePage, include_in_schema=False)
@router.get("/", response_model=NamespacePage)
def list_namespaces(request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                    session: Session = Depends(catalog_session),
                    limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                    search: str = "", ordering: str = "name"):
    statement = select(Namespace).where(visible_namespaces_predicate(session, actor))
    term = search.strip()
    if term:
        condition = func.lower(Namespace.name).contains(term.lower(), autoescape=True)
        try:
            condition = or_(condition, Namespace.uid == UUID(term))
        except ValueError:
            pass
        statement = statement.where(condition)
    order = ordering
    column = {"name": Namespace.name, "uid": Namespace.uid, "created_at": Namespace.created_at}.get(order.lstrip("-"))
    if column is None:
        raise HTTPException(422, "Unsupported namespace ordering.")
    statement = statement.order_by(column.desc() if order.startswith("-") else column.asc(), Namespace.uid)
    return page_records(request, session, statement, lambda rows: namespace_payloads(session, actor, rows))


class NamespaceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    description: str | None = None


@router.post("", status_code=201, response_model=NamespaceRecord, include_in_schema=False)
@router.post("/", status_code=201, response_model=NamespaceRecord)
def create_namespace(payload: NamespaceCreate, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                     session: Session = Depends(catalog_session)):
    """Any person creates a namespace whose name is free and becomes its owner (ADR 0024).

    The name is cleaned (``erp-base`` is ``erp_base``) and becomes a schema of the database,
    or on MySQL a database; on SQLite it only begins the names of its tables (ADR 0042).
    """
    if is_workload(actor):
        raise HTTPException(403, "Workloads never create namespaces.")
    repository = CatalogRepository(session)
    lock_catalog(session)
    try:
        name = namespace_name(payload.name)
        source_uid = repository.runtime_source_uid()
        existing = repository.namespace_named(data_source_uid=source_uid, name=name)
        grants = GrantRepository(session)
        # On MySQL an interrupted creation is completed by whoever began it.
        if existing is not None and not (existing.container == "creating" and grants.may_access_namespace(
                namespace_uid=existing.uid, actor=actor, action="tables.create")):
            raise HTTPException(409, {"code": "namespace_name_taken", "namespace": name,
                                      "owners": namespace_owners(session, existing, actor)})
        namespace = existing
        if namespace is None:
            namespace = add_namespace(session, source_uid=source_uid, name=name,
                                      description=(payload.description or "").strip() or None)
            grants.set_namespace_grant(namespace_uid=namespace.uid, principal_kind="user",
                                       principal_uid=actor.user_uid, role="owner",
                                       granted_by_user_uid=actor.user_uid, source="creator")
        ensure_container(session, namespace)
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc
    result = namespace_payloads(session, actor, (namespace,))[0]
    session.commit()
    return result


class BranchAccessDeclaration(BaseModel):
    """The roles of the caller's own branch, by namespace name (ADR 0029)."""
    model_config = ConfigDict(extra="forbid")

    roles: dict[str, str] = Field(default_factory=dict, max_length=200)


@router.post("/branch-access/")
def declare_branch_access_route(payload: BranchAccessDeclaration,
                                actor: TrustedActorFacts = Depends(trusted_actor_facts),
                                session: Session = Depends(catalog_session)):
    """A migration declares the roles of every workload on its own branch (ADR 0029).

    The request never names a branch: the API uses the caller's. Each role is at most the
    caller's own role on the namespace, never ``owner``; the caller needs ``tables.create``.
    The declaration replaces the branch's previous one; ``explicit`` bindings are kept.
    """
    try:
        result = declare_branch_access(session, actor, payload.roles)
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc
    session.commit()
    return result


@router.get("/{namespace_uid}/", response_model=NamespaceRecord)
def retrieve_namespace(namespace_uid: UUID, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                       session: Session = Depends(catalog_session)):
    return namespace_payloads(session, actor, (visible_namespace(session, actor, namespace_uid),))[0]


class NamespacePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str | None = None


@router.patch("/{namespace_uid}/", response_model=NamespaceRecord)
def patch_namespace(namespace_uid: UUID, payload: NamespacePatch,
                    actor: TrustedActorFacts = Depends(trusted_actor_facts),
                    session: Session = Depends(catalog_session)):
    """Describe the namespace's application or source; needs namespaces.update."""
    namespace = visible_namespace(session, actor, namespace_uid)
    if not GrantRepository(session).may_access_namespace(namespace_uid=namespace_uid, actor=actor,
                                                         action="namespaces.update"):
        raise HTTPException(403, "namespaces.update on the namespace is required.")
    if "description" in payload.model_fields_set:
        namespace.description = (payload.description or "").strip() or None
    session.flush()
    result = namespace_payloads(session, actor, (namespace,))[0]
    session.commit()
    return result


@router.get("/{namespace_uid}/tables/")
def namespace_tables(namespace_uid: UUID, request: Request,
                     actor: TrustedActorFacts = Depends(trusted_actor_facts),
                     session: Session = Depends(catalog_session)):
    visible_namespace(session, actor, namespace_uid)
    try:
        filters = {"namespace_uid": str(namespace_uid),
                   "limit": int(request.query_params.get("limit", 25)),
                   "offset": int(request.query_params.get("offset", 0))}
        kind = request.query_params.get("kind", "")
        if kind:
            if kind not in {"relational", "time_index"}:
                raise HTTPException(422, "Invalid table kind.")
            filters["time_indexed"] = kind == "time_index"
        if request.query_params.get("search"):
            filters["q"] = request.query_params["search"]
        page = filter_visible_tables(session, actor=actor, filters=filters)
    except (ValueError, CatalogInvariantError) as exc:
        raise HTTPException(422, str(exc)) from exc
    limit, offset = filters["limit"], filters["offset"]
    return {"count": page.count,
            "next": str(request.url.include_query_params(offset=offset + limit, limit=limit))
            if offset + len(page.results) < page.count else None,
            "previous": str(request.url.include_query_params(offset=max(0, offset - limit), limit=limit))
            if offset else None,
            "results": project_table_response(request, session, rows=page.results, actor=actor)}
