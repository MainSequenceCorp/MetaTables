"""The /ontology/ routes: Auto Ontology's search and SQL writing, under MetaTables' access."""

from __future__ import annotations

from contextlib import contextmanager
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import require_admin_actor, trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_response import project_table_response
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.ontology.access import VisibleTables, tables_in_sql
from metatables.api.ontology.client import (
    OntologyClient,
    OntologyRefused,
    OntologyStarting,
    OntologyUnavailable,
)

router = APIRouter(prefix="/ontology", tags=["Ontology"])

NOT_DEPLOYED = {
    "code": "ontology_not_deployed",
    "message": "Search needs Auto Ontology deployed with this API. This deployment runs none: "
               "list tables with name, namespace and label filters, or ask whoever deploys "
               "the API to add Auto Ontology.",
}
MAX_LIMIT = 100
MAX_TERM_LOOKUPS = 10
MAX_QUESTION = 2000
# For one request, waiting for a sleeping Auto Ontology to start included. Under the 120 s
# bound of one in-process API call from an MCP tool.
ANSWER_SECONDS = 110.0


def ontology_client(request: Request) -> OntologyClient:
    client = getattr(request.app.state, "ontology_client", None)
    if client is None:
        raise HTTPException(status_code=501, detail=NOT_DEPLOYED)
    return client


@contextmanager
def _asking():
    """Ask Auto Ontology in the time there is, and answer for it when it does not."""
    from mainsequence.client import request_deadline

    try:
        with request_deadline(ANSWER_SECONDS):
            yield
    except OntologyStarting as exc:
        raise HTTPException(status_code=503, headers={"Retry-After": str(exc.retry_after)}, detail={
            "code": "ontology_starting",
            "message": f"Auto Ontology is starting. Ask again in {exc.retry_after} seconds."}) from exc
    except OntologyUnavailable as exc:
        raise HTTPException(status_code=502, detail={
            "code": "ontology_unavailable", "message": f"Auto Ontology did not answer ({exc})."}) from exc


def _limit(request: Request, default: int = 20) -> int:
    raw = request.query_params.get("limit")
    try:
        limit = int(raw) if raw is not None else default
    except ValueError:
        limit = 0
    if not 1 <= limit <= MAX_LIMIT:
        raise HTTPException(status_code=422, detail=f"limit must be between 1 and {MAX_LIMIT}.")
    return limit


def _q(request: Request) -> str:
    q = " ".join((request.query_params.get("q") or "").split())
    if len(q) < 2:
        raise HTTPException(status_code=422, detail="q needs at least two characters.")
    return q


@router.get("/status/")
def status(request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts)) -> dict:
    """Whether this deployment of the API runs Auto Ontology."""
    return {"deployed": getattr(request.app.state, "ontology_client", None) is not None}


class Subscription(BaseModel):
    """A subscription or key saved on the platform, and one of its models."""

    provider: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=200)
    credential_uid: UUID


def _subscription_client(client: OntologyClient = Depends(ontology_client)) -> OntologyClient:
    if not client.takes_a_subscription:
        raise HTTPException(status_code=409, detail={
            "code": "ontology_model_elsewhere",
            "message": "This Auto Ontology runs outside this deployment and has a model of its own."})
    return client


@router.get("/model/", dependencies=[Depends(require_admin_actor)])
def get_model(client: OntologyClient = Depends(_subscription_client)) -> dict:
    """The AI subscription questions use, and the platform User that needs the use of it."""
    with _asking():
        return {"model": client.subscription(), "workload_user_uid": client.workload_user_uid()}


@router.put("/model/", dependencies=[Depends(require_admin_actor)])
def put_model(body: Subscription, client: OntologyClient = Depends(_subscription_client)) -> dict:
    """Choose it. Auto Ontology first asks its model for one word, so it needs the use of it already."""
    with _asking():
        try:
            chosen = client.choose_subscription(body.provider, body.model, str(body.credential_uid))
        except OntologyRefused as exc:
            if exc.status != 422:
                raise
            raise HTTPException(status_code=422, detail={
                "code": "ontology_model_refused", "message": f"Not saved: {exc.detail}."}) from exc
        return {"model": chosen, "workload_user_uid": client.workload_user_uid()}


@router.delete("/model/", dependencies=[Depends(require_admin_actor)])
def delete_model(client: OntologyClient = Depends(_subscription_client)) -> dict:
    """Stop answering questions. Search goes on."""
    with _asking():
        client.forget_subscription()
        return {"model": None, "workload_user_uid": client.workload_user_uid()}


@router.get("/search/")
def search(
    request: Request,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    client: OntologyClient = Depends(ontology_client),
) -> dict:
    """Visible tables whose name, column, description, term or synonym contains ``q``."""
    q, limit = _q(request), _limit(request)
    with _asking():
        hits = client.search(q)
        terms = {hit.node_id: client.term(hit.node_id)
                 for hit in [h for h in hits if h.kind == "term"][:MAX_TERM_LOOKUPS]}
    names = {h.name for h in hits if h.kind == "table"} | {h.table for h in hits if h.kind == "column"}
    names |= {table for term in terms.values() for table in term.tables}
    visible = VisibleTables(session, actor, names)

    found: dict = {}

    def entry(row):
        return found.setdefault(row.uid, {"row": row, "matched_columns": [], "terms": []})

    for hit in hits:
        if hit.kind == "table" and (row := visible.find(hit.schema, hit.name)) is not None:
            entry(row)
    for hit in hits:
        if hit.kind == "column" and (row := visible.find(hit.schema, hit.table)) is not None:
            columns = entry(row)["matched_columns"]
            if hit.name not in columns:
                columns.append(hit.name)
    for term in terms.values():
        for table in term.tables:
            if (row := visible.find("", table)) is not None:
                entry(row)["terms"].append({"name": term.name, "synonyms": list(term.synonyms)})
    kept = list(found.values())[:limit]
    tables = project_table_response(request, session, rows=[e["row"] for e in kept], actor=actor)
    return {
        "q": q,
        "count": len(kept),
        "results": [{"table": table, "matched_columns": e["matched_columns"], "terms": e["terms"]}
                    for e, table in zip(kept, tables)],
    }


@router.get("/terms/")
def terms(
    request: Request,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    client: OntologyClient = Depends(ontology_client),
) -> dict:
    """Business terms whose name contains ``q``, each with its visible tables only."""
    q, limit = _q(request), min(_limit(request, default=10), 25)
    with _asking():
        listed = client.terms(q, limit=limit)
    visible = VisibleTables(session, actor, {t for term in listed for t in term.tables})
    results = []
    for term in listed:
        rows = [row for table in term.tables if (row := visible.find("", table)) is not None]
        if rows:  # a term is shown only with a table the caller may see
            results.append({
                "name": term.name, "synonyms": list(term.synonyms),
                "tables": [{"uid": str(row.uid), "physical_schema": row.physical_schema,
                            "physical_table_name": row.physical_table_name} for row in rows],
            })
    return {"q": q, "count": len(results), "results": results}


@router.get("/deep-search/")
def deep_search(
    request: Request,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    client: OntologyClient = Depends(ontology_client),
) -> dict:
    """The SQL Auto Ontology writes for a question, and the visible tables it reads.

    Rows and prose Auto Ontology produced are never returned: the caller runs the SQL
    through ``/meta-tables/run-query/`` with their own access. A statement that names
    a table the caller cannot see is withheld.
    """
    question = " ".join((request.query_params.get("question") or "").split())
    if not 3 <= len(question) <= MAX_QUESTION:
        raise HTTPException(status_code=422,
                            detail=f"question needs between 3 and {MAX_QUESTION} characters.")
    with _asking():
        sql = client.ask(question)
    rows = tables_in_sql(session, actor, sql) if sql else []
    if not sql or not rows:
        return {"question": question, "answered": False, "sql": None, "tables": []}
    tables = project_table_response(request, session, rows=rows, actor=actor)
    return {"question": question, "answered": True, "sql": sql, "tables": tables}
