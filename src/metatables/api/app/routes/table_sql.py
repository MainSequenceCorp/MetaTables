"""Public SQL client actions with application-owned catalog grants."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Annotated, Any, Callable, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.backend.backends.connection_pool import CONNECTIONS_BUSY
from metatables.api.backend.backends.operations import (
    PhysicalConnectionUnavailable,
    PhysicalIndexStatisticsError,
    SQLExecutionError,
    execute_sql,
    execute_sql_transaction,
    rebuild_index_statistics,
)
from metatables.api.backend.backends.registry import backend_for
from metatables.api.backend.backends.restricted_sql import (
    MAX_TRANSACTION_STATEMENTS,
    WRITTEN_RELATIONS,
)
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.runtime_binding import RuntimeBindingError
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_row, lock_shared_catalog
from metatables.api.backend.persistence.models import MetaTable, SQLTablePolicy, TimeIndexTable
from metatables.api.backend.persistence.table_queries import TableQueryRepository
from metatables.api.request_timing import phase
from metatables.contracts.transfer import TransferError

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])
logger = logging.getLogger(__name__)

# A write's outcome for each time-index table it changed (MetaTables #117): rebuilt, or why
# the stored statistics stayed as they were. The rebuild's too_many_index_coordinates is one.
REBUILT = "rebuilt"
NOT_READABLE = "not_readable"
# The statistics could not be rebuilt or stored; they still describe the rows before the write.
RECONCILIATION_REQUIRED = "reconciliation_required"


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
    # "named" is no engine's paramstyle since #121. It is still read, so a statement that a
    # client before 0.1.71 compiled for SQLite gets compiled_sql_dialect_mismatch.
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


def _relation_key(backend, schema, name):
    """A table's physical identity as the engine reports written relations."""
    catalog = backend.catalog
    return catalog.schema(catalog.registration_schema(backend.source, schema)), name


def _refresh_one(session, backend, identity, uid, keys):
    """Rebuild one written time-index table's stored statistics; None when it keeps none."""
    # Locked on every engine: only the shared guard is held here (MetaTables #167).
    table = lock_row(session, MetaTable, uid)
    specialization = lock_row(session, TimeIndexTable, uid)
    if (
        table is None or specialization is None or table.data_source_uid != backend.source.uid
        or table.provisioning_status != "active"
        or _relation_key(backend, table.physical_schema, table.physical_table_name) not in keys
    ):
        return None  # The table changed after the write; that change owns its statistics.
    if not specialization.index_stats:
        return None  # Nothing stored can be stale; the first chunk insert builds them.
    policy = session.get(SQLTablePolicy, uid)
    if policy is None or (policy.schema_name or "main", policy.table_name) not in identity.readable:
        # Only a foreign key's action can write a table its caller cannot read.
        return NOT_READABLE
    dimensions = tuple(specialization.index_names[1:])
    column_types = TableQueryRepository(session).column_types(
        table_uid=uid, names=(specialization.time_index_name, *dimensions)
    )
    try:
        stats = rebuild_index_statistics(
            source=replace(backend.source, execution_identity=identity),
            physical_schema=table.physical_schema,
            physical_table_name=table.physical_table_name,
            time_index_name=specialization.time_index_name,
            identity_dimensions=dimensions,
            column_types=column_types,
        )
    except PhysicalIndexStatisticsError as exc:
        if exc.code == "too_many_index_coordinates":
            return exc.code
        logger.warning("Time-index statistics rebuild failed: %s", exc.code, exc_info=True)
        return RECONCILIATION_REQUIRED
    except (DataSourceAdmissionError, DataSourceIntegrationError, PhysicalConnectionUnavailable,
            TransferError):
        # Never fail the write: the next rebuild of this table corrects its statistics.
        logger.warning("Time-index statistics rebuild did not run", exc_info=True)
        return RECONCILIATION_REQUIRED
    # An emptied table keeps no statistics, as after delete-after-date.
    specialization.index_stats = stats if stats["_GLOBAL_"]["max"] is not None else {}
    return REBUILT


def _written_time_index_tables(session, backend, written):
    """The UIDs of the active time-index tables among a write's written relations, sorted."""
    keys = set(written)
    if not keys:
        return []
    candidates = session.execute(
        select(MetaTable.uid, MetaTable.physical_schema, MetaTable.physical_table_name)
        .join(TimeIndexTable, TimeIndexTable.meta_table_uid == MetaTable.uid)
        .where(
            MetaTable.data_source_uid == backend.source.uid,
            MetaTable.provisioning_status == "active",
            MetaTable.physical_table_name.in_(sorted({name for _, name in keys})),
        )
    ).all()
    return sorted(uid for uid, schema, name in candidates if _relation_key(backend, schema, name) in keys)


def _writable_time_index_relations(session, backend, identity):
    """The DataSource's time-index tables the caller may write, as an engine reports them."""
    rows = session.execute(
        select(SQLTablePolicy.schema_name, SQLTablePolicy.table_name,
               MetaTable.physical_schema, MetaTable.physical_table_name)
        .join(MetaTable, MetaTable.uid == SQLTablePolicy.table_uid)
        .join(TimeIndexTable, TimeIndexTable.meta_table_uid == MetaTable.uid)
        .where(MetaTable.data_source_uid == backend.source.uid)
    ).all()
    return frozenset(
        _relation_key(backend, schema, name)
        for policy_schema, policy_table, schema, name in rows
        if (policy_schema or "main", policy_table) in identity.writable
    )


def _refresh_index_statistics(session, backend, identity, written, uids, *, shared):
    """Make the stored statistics of each time-index table a write changed describe its rows.

    Each outcome is ``rebuilt`` or why the stored statistics stayed as they were; a
    table that keeps no statistics is left out (MetaTables #117, ADR 0026). ``shared``:
    the physical writes are still uncommitted in ``session``'s transaction, which then
    commits both. Otherwise they have committed: each table is rebuilt under its catalog
    row lock, which every statistics writer holds, and committed on its own. A failure
    there leaves that table's statistics as they were and never fails the committed write.
    """
    keys, outcomes = set(written), {}
    for uid in uids:
        if shared:
            outcome = _refresh_one(session, backend, identity, uid, keys)
        else:
            try:
                lock_shared_catalog(session)
                outcome = _refresh_one(session, backend, identity, uid, keys)
                session.commit()
            except Exception:
                session.rollback()
                logger.warning("Time-index statistics were not stored after a committed write",
                               exc_info=True)
                outcome = RECONCILIATION_REQUIRED
        if outcome is not None:
            outcomes[str(uid)] = outcome
    return outcomes


def _execute(executor, backend, session, actor, **kwargs):
    try:
        with phase("resolution"):
            identity = backend.access.admit_committed(
                session, actor, write=kwargs.get("operation", "select") != "select"
            )
        with phase("execution"):
            result = executor(source=backend.source, identity=identity, **kwargs)
            if WRITTEN_RELATIONS in result and result[WRITTEN_RELATIONS] is None:
                # MySQL and SQL Server cannot tell what a write changed: count every
                # time-index table the caller may write instead (MetaTables #141).
                result[WRITTEN_RELATIONS] = _writable_time_index_relations(session, backend, identity)
            written = result.pop(WRITTEN_RELATIONS, None)
            if written is not None:
                uids = _written_time_index_tables(session, backend, written)
                context = getattr(backend.source, "operation_context", None)
                # On the local runtime the tables commit with the catalog session.
                shared = context is not None and context.session is session
                if shared:
                    result["index_statistics"] = _refresh_index_statistics(
                        session, backend, identity, written, uids, shared=True
                    )
            session.commit()
            if written is not None and not shared:
                result["index_statistics"] = _refresh_index_statistics(
                    session, backend, identity, written, uids, shared=False
                )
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
