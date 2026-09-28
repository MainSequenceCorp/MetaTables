"""Public update chunk upload with local edit admission and bounded decoding."""

from __future__ import annotations

import base64
import binascii
import json
import zlib
from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_introspection import data_source_provider
from api.backend.domain.data_source_rules import DataSourceAdmissionError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.data_source_provider import DataSourceProvider
from api.backend.integrations.postgresql_connection import PhysicalConnectionUnavailable
from api.backend.integrations.postgresql_time_index_write import (
    TimeIndexWriteError,
    TimeIndexWriteOutcomeUnknown,
    TimeIndexWriteSnapshot,
    write_postgresql_time_index_chunk,
)
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import MetaTable, MetaTableColumn, TimeIndexTable, UpdateNode

router = APIRouter(prefix="/time-index-table-updates", tags=["TimeIndexTableUpdates"])


class ChunkUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: str = Field(min_length=1)
    chunk_stats: dict | None = None
    overwrite: bool = False
    chunk_index: int = Field(default=0, ge=0)
    total_chunks: int = Field(default=1, ge=1)


def physical_chunk_writer() -> Callable[..., TimeIndexWriteSnapshot]:
    return write_postgresql_time_index_chunk


def _decode_chunk(encoded: str) -> list[dict]:
    if len(encoded) > 12_000_000:
        raise HTTPException(status_code=413, detail="Chunk is too large.")
    try:
        compressed = base64.b64decode(encoded, validate=True)
        if len(compressed) > 8_000_000:
            raise HTTPException(status_code=413, detail="Chunk is too large.")
        inflater = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
        decoded = inflater.decompress(compressed, 24_000_001)
        if len(decoded) > 24_000_000 or inflater.unconsumed_tail:
            raise HTTPException(status_code=413, detail="Chunk is too large.")
        if not inflater.eof or inflater.unused_data:
            raise ValueError("Invalid gzip stream")
        records = json.loads(decoded)
    except HTTPException:
        raise
    except (binascii.Error, UnicodeDecodeError, zlib.error, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Invalid compressed DataFrame chunk.") from exc
    if not isinstance(records, list) or not records or any(not isinstance(row, dict) for row in records):
        raise HTTPException(status_code=422, detail="Chunk must contain records.")
    if len(records) > 10_000:
        raise HTTPException(status_code=413, detail="Chunk has too many records.")
    return records


@router.post("/{update_uid}/insert-data-into-table/", status_code=204)
def insert_data_into_table(
    update_uid: UUID,
    payload: ChunkUpload,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    physical_write: Callable[..., TimeIndexWriteSnapshot] = Depends(physical_chunk_writer),
) -> Response:
    """Serialize catalog and physical writes per Environment; ignore untrusted client statistics."""
    if payload.chunk_index >= payload.total_chunks:
        raise HTTPException(status_code=422, detail="Invalid chunk index.")
    lock_environment(session, actor.environment_uid)
    update = session.get(UpdateNode, update_uid)
    table = session.get(MetaTable, update.output_table_uid, with_for_update=True) if update else None
    specialization = session.get(TimeIndexTable, table.uid, with_for_update=True) if table else None
    if (
        update is None or table is None or specialization is None
        or update.organization_uid != actor.organization_uid
        or update.environment_uid != actor.environment_uid
        or table.organization_uid != actor.organization_uid
        or table.environment_uid != actor.environment_uid
        or table.provisioning_status != "active"
        or not GrantRepository(session).may_access_table(
            table_uid=table.uid, actor=actor, edit=True
        )
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    records = _decode_chunk(payload.data)
    allowed_columns = tuple(session.scalars(
        select(MetaTableColumn.name).where(MetaTableColumn.meta_table_uid == table.uid)
    ))
    try:
        source = sources.get(
            table.data_source_uid,
            organization_uid=actor.organization_uid,
            environment_uid=actor.environment_uid,
        )
        from api.backend.contracts.values import coerce_record
        column_types = dict(session.execute(select(MetaTableColumn.name, MetaTableColumn.data_type).where(MetaTableColumn.meta_table_uid == table.uid)).all())
        records = [coerce_record(row, column_types) for row in records]
        snapshot = physical_write(
            source=source,
            physical_schema=table.physical_schema,
            physical_table_name=table.physical_table_name,
            time_index_name=specialization.time_index_name,
            identity_dimensions=tuple(specialization.index_names[1:]),
            allowed_columns=allowed_columns,
            records=records,
            overwrite=payload.overwrite,
        )
    except DataSourceAdmissionError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        session.rollback()
        raise HTTPException(status_code=503, detail="DataSource is unavailable.") from exc
    except TimeIndexWriteOutcomeUnknown as exc:
        session.rollback()
        raise HTTPException(status_code=503, detail=exc.code) from exc
    except TimeIndexWriteError as exc:
        session.rollback()
        status = 409 if exc.code == "physical_time_index_write_failed" else 422
        raise HTTPException(status_code=status, detail=exc.code) from exc
    specialization.index_stats = snapshot.multi_index_stats
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        raise HTTPException(
            status_code=503,
            detail="Catalog reconciliation is required after physical insertion.",
        ) from exc
    return Response(status_code=204)
