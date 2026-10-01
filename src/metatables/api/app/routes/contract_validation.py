"""HTTP projection of the API-independent relational contract validator."""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request, trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.backend.contracts.table_contracts import (
    ContractValidationError,
    normalize_table_contract,
)
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.table_queries import TableQueryRepository

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


class ContractValidationRequest(BaseModel):
    table_contract: dict[str, Any] = Field(description="Relational table contract to validate")
    management_mode: Literal["platform_managed", "external_registered"] | None = None


class ExistingContractValidationRequest(BaseModel):
    table_contract: dict[str, Any] | None = None
    management_mode: Literal["platform_managed", "external_registered"] | None = None


@router.post("/validate-contract")
@router.post("/validate-contract/", include_in_schema=False)
def validate_contract(
    payload: ContractValidationRequest,
    _caller: AdmittedCaller = Depends(admit_request),
) -> dict[str, Any]:
    """Normalize a submitted contract without accessing catalog or physical data."""
    try:
        normalized = normalize_table_contract(
            payload.table_contract, management_mode=payload.management_mode
        )
    except ContractValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": exc.code, "field": exc.field, "message": str(exc)},
        ) from exc
    return {
        "ok": True,
        "contract_version": normalized["version"],
        "normalized_contract": normalized,
    }


@router.post("/{table_uid}/validate-contract")
def validate_existing_contract(
    table_uid: UUID,
    payload: ExistingContractValidationRequest,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict[str, Any]:
    """Validate a visible table's contract using local MetaTables grants."""
    table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor)
    if table is None:
        raise HTTPException(status_code=404, detail="MetaTable not found.")
    try:
        normalized = normalize_table_contract(
            payload.table_contract or table.table_contract or {},
            management_mode=payload.management_mode or table.management_mode,
            allow_platform_managed_physical_table_name=payload.table_contract is None,
        )
    except ContractValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": exc.code, "field": exc.field, "message": str(exc)},
        ) from exc
    return {
        "ok": True,
        "meta_table_uid": str(table.uid),
        "contract_version": normalized["version"],
        "normalized_contract": normalized,
    }
