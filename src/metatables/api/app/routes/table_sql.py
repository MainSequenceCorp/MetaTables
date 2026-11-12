"""Public SQL client actions with application-owned catalog grants."""

from __future__ import annotations

from typing import Annotated, Any, Callable, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.backend.backends.connection_pool import CONNECTIONS_BUSY
from metatables.api.backend.backends.operations import (
    PhysicalConnectionUnavailable,
    SQLExecutionError,
    execute_sql,
    execute_sql_transaction,
)
from metatables.api.backend.backends.registry import backend_for
from metatables.api.backend.backends.restricted_sql import MAX_TRANSACTION_STATEMENTS
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.runtime_binding import RuntimeBindingError
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import MetaTable
from metatables.api.request_timing import phase

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


def sql_executor() -> Callable:
    return execute_sql


def sql_transaction_executor() -> Callable:
    return execute_sql_transaction


# Request errors in a statement list that the caller must fix before resending (ADR 0026).
STATEMENT_LIST_REFUSALS = {
    "compiled_sql_statement_list_unsupported",
    "compiled_sql_statement_list_requires_write",
    "compiled_sql_statement_list_size",
}


def authorized_table(session, actor, uid, *, action="tables.get", reserved_policy="reject"):
    table = session.get(MetaTable, uid)
    if table is None or not GrantRepository(session).may_access_table(
        table_uid=uid, actor=actor, action=action
    ):
        raise HTTPException(404, "MetaTable not found.")
    if table.provisioning_status != "active" and reserved_policy != "reconcile":
        raise HTTPException(409, "MetaTable is reserved.")
    return table


class Statement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sql: str = Field(min_length=1, max_length=1000000)
    parameters: dict[str, Any] | list[Any] = Field(default_factory=dict)
    parameter_types: dict[str, str] | None = None
    # Result columns the API renders by type; "uuid" is dashed text on every engine (ADR 0027).
    result_types: dict[str, Literal["uuid"]] | None = None
    paramstyle: Literal["pyformat", "named", "qmark"] = "pyformat"


class Limits(BaseModel):
    max_rows: int = Field(default=1000, ge=1, le=10000)
    offset: int = Field(default=0, ge=0)
    statement_timeout_ms: int = Field(default=15000, ge=1, le=60000)


class CompiledOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal["compiled-sql.v1"] = "compiled-sql.v1"
    dialect: Literal["postgresql", "sqlite", "mysql", "mssql"] = "postgresql"
    operation: Literal["select", "insert", "update", "delete", "upsert"]
    statement: Statement
    data_source_uid: UUID
    limits: Limits = Field(default_factory=Limits)


def _resolve_backend(sources, uid):
    try:
        with phase("resolution"):
            return backend_for(sources.get(uid))
    except DataSourceAdmissionError as exc:
        raise HTTPException(exc.status_code, exc.code) from exc
    except RuntimeBindingError as exc:
        if exc.code != "data_source_not_selected_runtime":
            raise HTTPException(503, "DataSource is unavailable.") from exc
        raise HTTPException(409, {
            "code": exc.code,
            "detail": "SQL requires the selected runtime DataSource. "
                      "Use registered-table read_rows() or iter_rows() for another source.",
        }) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        raise HTTPException(503, "DataSource is unavailable.") from exc


def _execute(executor, backend, session, actor, **kwargs):
    try:
        with phase("resolution"):
            identity = backend.access.admit_committed(
                session, actor, write=kwargs.get("operation", "select") != "select"
            )
        with phase("execution"):
            result = executor(source=backend.source, identity=identity, **kwargs)
            session.commit()
        return result
    except DataSourceAdmissionError as exc:
        raise HTTPException(exc.status_code, exc.code) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        raise HTTPException(503, "DataSource is unavailable.") from exc
    except SQLExecutionError as exc:
        session.rollback()
        raise HTTPException(
            503
            if exc.code
            in {
                "sql_security_not_initialized",
                "sql_identity_secret_required",
                "sql_permission_reconciliation_pending",
                CONNECTIONS_BUSY,
            }
            or exc.code.endswith("outcome_unknown")
            # A statement missed its row expectation; nothing was written (ADR 0026).
            else 409
            if exc.code == "compiled_sql_guard_failed"
            else 422
            if exc.code in STATEMENT_LIST_REFUSALS
            else 400,
            {"code": exc.code, "detail": exc.detail, **exc.extra},
            # Every connection stayed busy and no statement ran (ADR 0022).
            headers={"Retry-After": "1"} if exc.code == CONNECTIONS_BUSY else None,
        ) from exc


def _respond(result):
    """The JSON response FastAPI would build, timed as the request's serialization."""
    with phase("serialization"):
        return JSONResponse(jsonable_encoder(result))


@router.post("/execute-operation/")
def execute_operation(
    payload: CompiledOperation,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources=Depends(data_source_provider),
    executor=Depends(sql_executor),
):
    backend = _resolve_backend(sources, payload.data_source_uid)
    try:
        backend.sql.check_wire_contract(payload.dialect, payload.statement.paramstyle)
    except SQLExecutionError as exc:
        raise HTTPException(422, exc.code) from exc
    result = _execute(
        executor,
        backend,
        session,
        actor,
        operation=payload.operation,
        sql_text=payload.statement.sql,
        parameters=payload.statement.parameters,
        parameter_types=payload.statement.parameter_types,
        result_types=payload.statement.result_types,
        **payload.limits.model_dump(),
    )
    result["data_source_uid"] = str(payload.data_source_uid)
    return _respond(result)


class TransactionStatement(Statement):
    # Exactly n rows, or at least one. Rows are the statement's result rows, or the
    # rows it changed when it returns none.
    expect_rows: Annotated[int, Field(strict=True, ge=0)] | Literal["at_least_one"] | None = None
    label: str | None = Field(default=None, min_length=1, max_length=200)


class CompiledTransaction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal["compiled-sql.v1"] = "compiled-sql.v1"
    dialect: Literal["postgresql", "sqlite", "mysql", "mssql"] = "postgresql"
    # Statement lists are writes only: a read gains nothing from one transaction (ADR 0026).
    operation: Literal["insert", "update", "delete", "upsert"]
    statements: list[TransactionStatement] = Field(
        min_length=1, max_length=MAX_TRANSACTION_STATEMENTS
    )
    data_source_uid: UUID
    limits: Limits = Field(default_factory=Limits)


@router.post("/execute-transaction/")
def execute_transaction(
    payload: CompiledTransaction,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources=Depends(data_source_provider),
    executor=Depends(sql_transaction_executor),
):
    """Run compiled statements in order in one API-owned transaction (ADR 0026).

    The API commits after the last statement and rolls back on any error, on a
    statement that misses its ``expect_rows`` (409 ``compiled_sql_guard_failed``) and
    on caller SQL that ends or controls the transaction. The last statement's rows
    return in the ``execute-operation`` response shape.
    """
    backend = _resolve_backend(sources, payload.data_source_uid)
    if not getattr(backend.access, "statement_lists", False):
        raise HTTPException(422, {
            "code": "compiled_sql_statement_list_unsupported",
            "detail": "Statement lists run on PostgreSQL and SQLite DataSources only.",
        })
    try:
        for statement in payload.statements:
            backend.sql.check_wire_contract(payload.dialect, statement.paramstyle)
    except SQLExecutionError as exc:
        raise HTTPException(422, exc.code) from exc
    result = _execute(
        executor,
        backend,
        session,
        actor,
        operation=payload.operation,
        statements=[
            statement.model_dump(
                include={"sql", "parameters", "parameter_types", "result_types", "expect_rows", "label"}
            )
            for statement in payload.statements
        ],
        **payload.limits.model_dump(),
    )
    result["data_source_uid"] = str(payload.data_source_uid)
    return _respond(result)


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data_source_uid: UUID
    sql: str = Field(min_length=1, max_length=1000000)
    limits: Limits = Field(default_factory=Limits)


@router.post("/run-query/")
def run_query(
    payload: Query,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources=Depends(data_source_provider),
    executor=Depends(sql_executor),
):
    backend = _resolve_backend(sources, payload.data_source_uid)
    result = _execute(
        executor,
        backend,
        session,
        actor,
        sql_text=payload.sql,
        operation="select",
        raw_query=True,
        **payload.limits.model_dump(),
    )
    return _respond({
        "ok": True,
        "results": result["rows"],
        "truncated": result["truncated"],
        "max_rows": payload.limits.max_rows,
        "row_count": len(result["rows"]),
        "error": None,
    })
