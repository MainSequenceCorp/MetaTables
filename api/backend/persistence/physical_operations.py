"""Catalog-side journal for physical effects committed outside catalog SQL."""

from __future__ import annotations

import re
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import MetaTable, PhysicalOperation, utc_now

OperationKind = Literal["create_table", "drop_table", "clear_table", "schema_migration"]
_SAFE_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,99}\Z")


class PhysicalOperationRepository:
    """Record outcomes only; it does not open DataSource connections."""

    def __init__(self, session: Session):
        self.session = session

    def plan(
        self,
        *,
        table_uid: UUID,
        organization_uid: UUID,
        environment_uid: UUID,
        operation_kind: OperationKind,
        idempotency_key: str,
        requested_by_user_uid: UUID | None = None,
    ) -> tuple[PhysicalOperation, bool]:
        if operation_kind not in ("create_table", "drop_table", "clear_table", "schema_migration"):
            raise CatalogInvariantError("Unknown physical operation kind")
        if (
            not isinstance(idempotency_key, str)
            or not 1 <= len(idempotency_key) <= 128
            or idempotency_key.strip() != idempotency_key
        ):
            raise CatalogInvariantError("idempotency_key must be 1–128 non-space-padded characters")
        lock_environment(self.session, environment_uid)
        table = self.session.get(MetaTable, table_uid)
        if (
            table is None
            or table.organization_uid != organization_uid
            or table.environment_uid != environment_uid
        ):
            raise CatalogInvariantError("MetaTable does not exist in the requested Environment")
        existing = self.session.scalar(
            select(PhysicalOperation).where(
                PhysicalOperation.organization_uid == organization_uid,
                PhysicalOperation.environment_uid == environment_uid,
                PhysicalOperation.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            if existing.meta_table_uid != table_uid or existing.operation_kind != operation_kind:
                raise CatalogInvariantError("Idempotency key is already bound to another operation")
            return existing, False
        operation = PhysicalOperation(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=table.data_source_uid,
            meta_table_uid=table_uid,
            operation_kind=operation_kind,
            idempotency_key=idempotency_key,
            requested_by_user_uid=requested_by_user_uid,
            status="planned",
            attempt_count=0,
        )
        self.session.add(operation)
        self.session.flush()
        return operation, True

    def _lock_operation(self, operation_uid: UUID) -> PhysicalOperation:
        operation = self.session.get(PhysicalOperation, operation_uid)
        if operation is None:
            raise CatalogInvariantError("Physical operation does not exist")
        lock_environment(self.session, operation.environment_uid)
        return self.session.get(PhysicalOperation, operation_uid, with_for_update=True)

    def retry_failed(self, *, operation_uid: UUID) -> PhysicalOperation:
        """Permit a new attempt only when the previous effect definitely did not occur."""
        operation = self._lock_operation(operation_uid)
        if operation.status != "failed":
            raise CatalogInvariantError("Only a failed physical operation may be retried")
        operation.status = "planned"
        operation.safe_error_code = None
        operation.started_at = None
        operation.ended_at = None
        self.session.flush()
        return operation

    def start(self, *, operation_uid: UUID) -> PhysicalOperation:
        operation = self._lock_operation(operation_uid)
        if operation.status != "planned":
            raise CatalogInvariantError("Only a planned physical operation may start")
        operation.status = "running"
        operation.attempt_count += 1
        operation.started_at = utc_now()
        self.session.flush()
        return operation

    def record_applied(self, *, operation_uid: UUID) -> PhysicalOperation:
        operation = self._lock_operation(operation_uid)
        if operation.status == "applied":
            return operation
        if operation.status != "running":
            raise CatalogInvariantError("Only a running operation may be marked applied")
        operation.status = "applied"
        operation.ended_at = utc_now()
        self.session.flush()
        return operation

    def record_failed(self, *, operation_uid: UUID, safe_error_code: str) -> PhysicalOperation:
        """Use only when the physical adapter knows the effect did not occur."""
        if not isinstance(safe_error_code, str) or not _SAFE_CODE_RE.fullmatch(safe_error_code):
            raise CatalogInvariantError("safe_error_code must be a short machine code")
        operation = self._lock_operation(operation_uid)
        if operation.status == "failed" and operation.safe_error_code == safe_error_code:
            return operation
        if operation.status != "running":
            raise CatalogInvariantError("Only a running operation may be marked failed")
        operation.status = "failed"
        operation.safe_error_code = safe_error_code
        operation.ended_at = utc_now()
        self.session.flush()
        return operation

    def require_reconciliation(self, *, operation_uid: UUID) -> PhysicalOperation:
        """Mark an unknown external outcome; never retry it blindly."""
        operation = self._lock_operation(operation_uid)
        if operation.status == "reconciliation_required":
            return operation
        if operation.status != "running":
            raise CatalogInvariantError("Only a running operation may require reconciliation")
        operation.status = "reconciliation_required"
        operation.ended_at = utc_now()
        self.session.flush()
        return operation

    def resolve_reconciliation(
        self, *, operation_uid: UUID, physical_effect_applied: bool
    ) -> PhysicalOperation:
        """Record a separately verified physical outcome after inspection."""
        if not isinstance(physical_effect_applied, bool):
            raise CatalogInvariantError("physical_effect_applied must be a boolean")
        operation = self._lock_operation(operation_uid)
        if operation.status != "reconciliation_required":
            raise CatalogInvariantError("Operation does not require reconciliation")
        operation.status = "applied" if physical_effect_applied else "failed"
        operation.safe_error_code = None if physical_effect_applied else "effect_not_applied"
        operation.ended_at = utc_now()
        self.session.flush()
        return operation
