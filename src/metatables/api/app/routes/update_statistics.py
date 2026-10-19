"""Updater statistics writes through the public client contract."""

from __future__ import annotations

import base64
import binascii
import json
import zlib
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.backend.domain.index_statistics import (
    IndexStatisticsError,
    merge_index_statistics,
)
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import TimeIndexTable, UpdateNode

router = APIRouter(prefix="/time-index-table-updates", tags=["TimeIndexTableUpdates"])


class CompressedStatistics(BaseModel):
    data: str


def _decode_statistics(encoded: str) -> dict:
    if len(encoded) > 350_000:
        raise HTTPException(status_code=422, detail="Update statistics exceed the size limit.")
    try:
        compressed = base64.b64decode(encoded, validate=True)
        inflater = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
        decoded = inflater.decompress(compressed, 1_000_001)
        if len(decoded) > 1_000_000 or inflater.unconsumed_tail or not inflater.eof or inflater.unused_data:
            raise ValueError("Invalid or oversized compressed statistics")
        result = json.loads(decoded)
    except (binascii.Error, UnicodeDecodeError, zlib.error, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Invalid compressed update statistics.") from exc
    if not isinstance(result, dict):
        raise HTTPException(status_code=422, detail="Update statistics must be an object.")
    return result


@router.post("/{update_uid}/set-last-update-index-time-from-update-stats/")
def set_index_time_from_statistics(
    update_uid: UUID,
    payload: CompressedStatistics,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    lock_catalog(session)
    update = session.get(UpdateNode, update_uid)
    if (
        update is None or not GrantRepository(session).may_access_table(table_uid=update.output_table_uid, actor=actor, action="tables.operate_updaters")
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    table = session.get(TimeIndexTable, update.output_table_uid, with_for_update=True)
    if table is None:
        raise HTTPException(status_code=409, detail="Output time-index table is missing.")
    decoded = _decode_statistics(payload.data)
    try:
        table.index_stats = merge_index_statistics(table.index_stats, decoded)
        session.commit()
    except IndexStatisticsError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "uid": str(update.uid),
        "update_hash": update.update_hash,
        "build_configuration": update.build_configuration,
        "output_table": str(update.output_table_uid),
        "ogm_dependencies_linked": update.ogm_dependencies_linked,
        "labels": [],
    }
