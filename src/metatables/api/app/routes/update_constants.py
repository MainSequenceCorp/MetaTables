"""HTTP projection of the updater constants, without catalog access."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.backend.domain.update_constants import update_constants

router = APIRouter(tags=["TimeIndexTableUpdates"])


@router.get("/time-index-table-update-constants")
def get_update_constants(
    _caller: AdmittedCaller = Depends(admit_request),
) -> dict[str, Any]:
    return update_constants()
