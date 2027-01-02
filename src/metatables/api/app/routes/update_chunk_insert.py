"""Public update chunk upload with local edit admission and bounded decoding."""

from __future__ import annotations

import base64
import binascii
import json
import zlib
from collections.abc import Callable
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.app.tracing import current_trace_id
from metatables.api.backend.backends.operations import (
    PhysicalConnectionUnavailable,
    TimeIndexConstraintError,
    TimeIndexWriteError,
    TimeIndexWriteFailed,
    TimeIndexWriteOutcomeUnknown,
    TimeIndexWriteSnapshot,
    write_time_index_chunk,
)
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import DataSourceProvider
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    MetaTable,
    MetaTableColumn,
    TimeIndexTable,
    UpdateNode,
)
from metatables.api.request_timing import log_fields

router = APIRouter(prefix="/time-index-table-updates", tags=["TimeIndexTableUpdates"])


class ChunkUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: str = Field(min_length=1, max_length=12_000_000)
    operation_id: UUID | None = None
    chunk_key: UUID | None = None
    retry_failed: bool = False

    @model_validator(mode="after")
    def receipt_identity(self):
        if (self.operation_id is None) != (self.chunk_key is None):
            raise ValueError("operation_id and chunk_key must be supplied together")
        return self

    chunk_stats: dict | None = None
    # The writer's progress for the whole upload, sent with its last chunk and merged
    # like set-last-update-index-time-from-update-stats (MetaTables #154).
    update_statistics: str | None = None
    overwrite: bool = False
    chunk_index: int = Field(default=0, ge=0)
    total_chunks: int = Field(default=1, ge=1)


def physical_chunk_writer() -> Callable[..., TimeIndexWriteSnapshot]:
    return write_time_index_chunk


def _refuse_plaintext(session, *, table_uid, records) -> None:
    """An encrypted column (ADR 0025) accepts envelopes only; the API never sees a key."""
    from metatables.contracts.envelope import is_envelope
    encrypted = [name for name, fragment in session.execute(
        select(MetaTableColumn.name, MetaTableColumn.contract_fragment)
        .where(MetaTableColumn.meta_table_uid == table_uid)
    ) if (fragment or {}).get("encryption")]
    for name in encrypted:
        if any(row.get(name) is not None and not is_envelope(row.get(name)) for row in records):
            raise HTTPException(
                status_code=422,
                detail={"code": "plaintext_in_encrypted_column", "column": name,
                        "message": f"Column {name!r} is encrypted; the client must encrypt it before upload."},
            )


def _decode_chunk(encoded: str) -> list[dict]:
    from metatables.contracts.transfer import DEFAULT_LIMITS, remaining_seconds
    remaining_seconds()
    if len(encoded) > DEFAULT_LIMITS.max_encoded_bytes:
        raise HTTPException(status_code=413, detail="Chunk is too large.")
    try:
        compressed = base64.b64decode(encoded, validate=True)
        if len(compressed) > DEFAULT_LIMITS.max_compressed_bytes:
            raise HTTPException(status_code=413, detail="Chunk is too large.")
        inflater = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
        decoded = inflater.decompress(compressed, DEFAULT_LIMITS.max_decoded_bytes + 1)
        if len(decoded) > DEFAULT_LIMITS.max_decoded_bytes or inflater.unconsumed_tail:
            raise HTTPException(status_code=413, detail="Chunk is too large.")
        if not inflater.eof or inflater.unused_data:
            raise ValueError("Invalid gzip stream")
        def reject_constant(value):
            raise ValueError("Non-finite JSON number")
        records = json.loads(decoded, parse_constant=reject_constant)
    except HTTPException:
        raise
    except (binascii.Error, UnicodeDecodeError, zlib.error, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Invalid compressed DataFrame chunk.") from exc
    if not isinstance(records, list) or not records or any(not isinstance(row, dict) for row in records):
        raise HTTPException(status_code=422, detail="Chunk must contain records.")
    if len(records) > DEFAULT_LIMITS.max_chunk_rows:
        raise HTTPException(status_code=413, detail="Chunk has too many records.")
    from metatables.contracts.transfer import wire_bytes
    if any(wire_bytes(row) > DEFAULT_LIMITS.max_row_bytes for row in records):
        raise HTTPException(413, "transfer_row_too_large")
    return records


@router.post("/{update_uid}/insert-data-into-table/", status_code=200)
def insert_data_into_table(
    update_uid: UUID,
    payload: ChunkUpload,
    request: Request,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    physical_write: Callable[..., TimeIndexWriteSnapshot] = Depends(physical_chunk_writer),
) -> Response:
    """Persist intent, then serialize writes to this table through finalization.

    A chunk that writes answers the table's statistics after it; a receipt that was
    already applied answers 204 without them.
    """
    if payload.chunk_index >= payload.total_chunks:
        raise HTTPException(status_code=422, detail="Invalid chunk index.")
    update = session.get(UpdateNode, update_uid)
    table = session.get(MetaTable, update.output_table_uid) if update else None
    specialization = session.get(TimeIndexTable, table.uid) if table else None
    if (
        update is None or table is None or specialization is None or (table.provisioning_status != 'active') or (not GrantRepository(session).may_access_table(table_uid=table.uid, actor=actor, action="tables.operate_updaters"))
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    records = _decode_chunk(payload.data)
    from metatables.api.backend.persistence.upload_receipts import ReceiptError, claim, finish
    try:
        outcome = claim(session, payload=payload, actor=actor, table=table,
                        update_uid=update_uid, records=records)
    except ReceiptError as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc
    # Even an applied receipt must pass current admission below.
    allowed_columns = tuple(session.scalars(
        select(MetaTableColumn.name).where(MetaTableColumn.meta_table_uid == table.uid)
    ))
    try:
        source = sources.get(
            table.data_source_uid,
        )
        from metatables.api.backend.backends.operations import caller_table_source
        source = caller_table_source(source, session, actor, write=True, table_uid=table.uid)
        session.refresh(update, with_for_update=True)
        if update.output_table_uid != table.uid:
            raise HTTPException(409, "Update output changed during admission.")
        if outcome == "applied":
            return Response(status_code=204)
        if payload.chunk_key is not None:
            from metatables.api.backend.persistence.models import UploadReceipt
            receipt = session.get(UploadReceipt, payload.chunk_key, with_for_update=True,
                                  populate_existing=True)
            if (receipt.status != "running"
                    or receipt.attempt_uid != session.info.get("upload_claim_attempt")):
                raise HTTPException(409, "upload_attempt_fenced")
        from metatables.api.backend.contracts.values import coerce_record
        column_types = dict(session.execute(select(MetaTableColumn.name, MetaTableColumn.data_type).where(MetaTableColumn.meta_table_uid == table.uid)).all())
        allowed_columns = tuple(column_types)
        records = [coerce_record(row, column_types) for row in records]
        _refuse_plaintext(session, table_uid=table.uid, records=records)
        snapshot = physical_write(
            source=source,
            physical_schema=table.physical_schema,
            physical_table_name=table.physical_table_name,
            time_index_name=specialization.time_index_name,
            identity_dimensions=tuple(specialization.index_names[1:]),
            allowed_columns=allowed_columns,
            column_types=column_types,
            records=records,
            overwrite=payload.overwrite,
        )
    except DataSourceAdmissionError as exc:
        session.rollback()
        if outcome == "claimed":
            finish(session, payload.chunk_key, "failed")
            session.commit()
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        session.rollback()
        if outcome == "claimed":
            finish(session, payload.chunk_key, "failed")
            session.commit()
        raise HTTPException(status_code=503, detail="DataSource is unavailable.") from exc
    except TimeIndexWriteOutcomeUnknown as exc:
        session.rollback()
        finish(session, payload.chunk_key, "reconciliation_required")
        session.commit()
        raise HTTPException(status_code=503, detail=exc.code) from exc
    except TimeIndexConstraintError as exc:
        session.rollback()
        finish(session, payload.chunk_key, "failed")
        session.commit()
        raise HTTPException(status_code=409, detail=exc.detail()) from exc
    except TimeIndexWriteFailed as exc:
        session.rollback()
        finish(session, payload.chunk_key, "failed")
        session.commit()
        log_fields(request.scope).update(
            write_failed_step=exc.step, write_failed_cause=exc.cause,
            write_failed_database_code=exc.database_code,
        )
        raise HTTPException(
            status_code=409, detail={**exc.detail(), "trace_id": current_trace_id()},
        ) from exc
    except TimeIndexWriteError as exc:
        session.rollback()
        finish(session, payload.chunk_key, "failed")
        session.commit()
        raise HTTPException(status_code=422, detail=exc.code) from exc
    index_stats = snapshot.multi_index_stats
    if payload.update_statistics is not None:
        from metatables.api.app.routes.update_statistics import _decode_statistics
        from metatables.api.backend.domain.index_statistics import (
            IndexStatisticsError,
            merge_index_statistics,
        )
        try:
            index_stats = merge_index_statistics(index_stats, _decode_statistics(payload.update_statistics))
        except IndexStatisticsError as exc:
            session.rollback()
            finish(session, payload.chunk_key, "failed")
            session.commit()
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    specialization.index_stats = index_stats
    finish(session, payload.chunk_key, "applied")
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        # Intent remains durable if this final catalog write also fails.
        finish(session, payload.chunk_key, "reconciliation_required")
        session.commit()
        raise HTTPException(
            status_code=503,
            detail="Catalog reconciliation is required after physical insertion.",
        ) from exc
    from metatables.api.app.routes.time_index_stats import stats_payload
    return JSONResponse(jsonable_encoder(stats_payload(index_stats)))


@router.get("/{update_uid}/upload-receipts/{chunk_key}/")
def upload_receipt_status(
    update_uid: UUID, chunk_key: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    """Inspect a retained outcome under the current caller and table edit grant."""
    from metatables.api.backend.persistence.models import UploadReceipt
    receipt = session.get(UploadReceipt, chunk_key)
    if (receipt is None or receipt.actor_uid != actor.user_uid or receipt.update_uid != update_uid
            or not GrantRepository(session).may_access_table(
                table_uid=receipt.table_uid, actor=actor, action="tables.operate_updaters")):
        raise HTTPException(404, "upload_receipt_not_found")
    return dict(chunk_key=str(receipt.key), operation_id=str(receipt.operation_uid),
                status=receipt.status, updated_at=receipt.updated_at,
                retention="indefinite", retry_allowed=receipt.status == "failed")


class ReceiptResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["applied", "not_applied"]
    evidence: str = Field(min_length=10, max_length=1000)


@router.post("/{update_uid}/upload-receipts/{chunk_key}/reconcile/")
def reconcile_upload_receipt(
    update_uid: UUID, chunk_key: UUID, payload: ReceiptResolution,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
) -> dict:
    """Record an administrator's verified outcome, fencing earlier attempts.

    Evidence is an operator attestation after inspection through table read APIs;
    it is never inferred from a timeout or from receipt age.
    """
    from uuid import uuid4

    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.persistence.models import UploadReceipt, utc_now

    if not actor.is_admin:
        raise HTTPException(403, "upload_reconciliation_requires_admin")
    receipt = session.get(UploadReceipt, chunk_key)
    if (receipt is None or receipt.update_uid != update_uid
            or not GrantRepository(session).may_access_table(table_uid=receipt.table_uid, actor=actor, action="tables.operate_updaters")):
        raise HTTPException(404, "upload_receipt_not_found")
    source = sources.get(receipt.source_uid)
    backend_for(source).catalog.lock(session)  # Wait for active admissions to finish.
    session.refresh(receipt, with_for_update=True)
    if receipt.status == "applied":
        raise HTTPException(409, "upload_already_applied")
    if not GrantRepository(session).may_access_table(table_uid=receipt.table_uid, actor=actor, action="tables.operate_updaters"):
        raise HTTPException(404, "upload_receipt_not_found")
    receipt.attempt_uid = uuid4()  # Fences an intent waiting to acquire admission.
    receipt.status = "applied" if payload.outcome == "applied" else "failed"
    receipt.updated_at = utc_now()
    receipt.reconciliation_note = f"{actor.user_uid}: {payload.evidence}"[:1000]
    session.commit()
    return dict(chunk_key=str(chunk_key), status=receipt.status)
