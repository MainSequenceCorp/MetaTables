"""Rules for catalog identity and lifecycle before any physical side effect."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from metatables.api.backend.contracts.storage_layouts import normalize_storage_layout
from metatables.api.backend.contracts.table_contracts import IDENTIFIER_RE
from metatables.contracts.namespaces import NamespaceNameError, split_sqlite_table_name
from metatables.contracts.namespaces import namespace_name as clean_namespace_name


class CatalogInvariantError(ValueError):
    """A proposed catalog transition violates a MetaTables invariant."""


class CatalogAccessError(CatalogInvariantError):
    """The caller lacks the Writer access a registration needs; ``detail`` says how to recover."""

    def __init__(self, code: str, message: str, **context):
        super().__init__(message)
        self.code = code
        self.detail = {"code": code, "message": message, **context}


@dataclass(frozen=True)
class TimeIndexSpec:
    time_index_name: str
    index_names: tuple[str, ...]
    columns_by_name: dict[str, object]
    storage_layout: dict | None = None
    cadence: str | None = None

    def normalized_layout(self) -> dict:
        if not self.index_names or self.index_names[0] != self.time_index_name:
            raise CatalogInvariantError("The first index must match time_index_name")
        if len(set(self.index_names)) != len(self.index_names):
            raise CatalogInvariantError("Time-index column names must be unique")
        return normalize_storage_layout(
            self.storage_layout,
            time_index_name=self.time_index_name,
            index_names=self.index_names,
            columns_by_name=self.columns_by_name,
        )


@dataclass(frozen=True)
class TableRegistration:
    data_source_uid: UUID
    physical_table_name: str
    management_mode: Literal["platform_managed", "external_registered"]
    schema_management_mode: Literal["backend_managed", "alembic_managed", "external_registered"]
    provisioning_status: Literal["reserved", "active"]
    table_contract: dict = field(default_factory=dict)
    physical_schema: str | None = None
    identifier: str | None = None
    namespace_uid: UUID | None = None
    description: str | None = None
    migration_package: str | None = None
    migration_namespace: str | None = None
    migration_provider_key: str | None = None
    time_index: TimeIndexSpec | None = None
    created_by_user_uid: UUID | None = None

    @property
    def kind(self) -> str:
        return "time_index" if self.time_index is not None else "relational"

    def canonical_schema(self) -> str:
        physical = self.table_contract.get("physical") or {}
        schema = (
            self.physical_schema if self.physical_schema is not None else physical.get("schema")
        )
        if schema is None or schema == "":
            return ""
        if not isinstance(schema, str):
            raise CatalogInvariantError("physical_schema must be a string")
        return schema if self.management_mode == "external_registered" else schema.strip()

    def normalized_identifier(self) -> str | None:
        value = (self.identifier or "").strip()
        return value or None

    def effective_migration_provider_key(self) -> str | None:
        if self.migration_provider_key:
            return self.migration_provider_key
        if self.migration_package and self.migration_namespace:
            return f"{self.migration_package}:{self.migration_namespace}"
        return None

    def validate(self) -> None:
        table_name = (
            self.physical_table_name.strip() if isinstance(self.physical_table_name, str) else ""
        )
        if self.management_mode == "external_registered":
            table_name = self.physical_table_name
            if not table_name or len(table_name) > 128 or "\x00" in table_name:
                raise CatalogInvariantError("Invalid external relation name")
        # On SQLite the stored name also holds the namespace, which has a limit of its own.
        elif (not IDENTIFIER_RE.fullmatch(table_name)
              or max(len(part or "") for part in split_sqlite_table_name(table_name)) > 63):
            raise CatalogInvariantError(
                "physical_table_name must be an unqualified SQL identifier of 1–63 characters"
            )
        if not isinstance(self.table_contract, dict):
            raise CatalogInvariantError("table_contract must be an object")
        contract_physical = self.table_contract.get("physical") or {}
        if not isinstance(contract_physical, dict):
            raise CatalogInvariantError("table_contract.physical must be an object")
        schema = self.canonical_schema()
        if len(schema) > 128 or "\x00" in schema:
            raise CatalogInvariantError(
                "physical_schema must contain at most 128 non-NUL characters"
            )
        if self.management_mode == "external_registered":
            if self.schema_management_mode != "external_registered":
                raise CatalogInvariantError("External registrations use external schema management")
            if self.provisioning_status != "active":
                raise CatalogInvariantError("External registrations cannot be reserved")
        elif self.schema_management_mode == "external_registered":
            raise CatalogInvariantError("Platform managed tables require an owned schema mode")
        if (
            self.schema_management_mode == "backend_managed"
            and self.provisioning_status != "reserved"
        ):
            raise CatalogInvariantError(
                "New backend-managed tables must be reserved until physical creation succeeds"
            )
        if (
            self.provisioning_status == "reserved"
            and (
                self.management_mode != "platform_managed"
                or self.schema_management_mode not in ("backend_managed", "alembic_managed")
            )
        ):
            raise CatalogInvariantError("Only platform-managed tables may be reserved")
        if self.schema_management_mode == "alembic_managed":
            if not all(
                (
                    self.migration_package,
                    self.migration_namespace,
                    self.effective_migration_provider_key(),
                )
            ):
                raise CatalogInvariantError("Alembic managed tables require migration identity")
        physical = contract_physical
        contract_schema = physical.get("schema")
        if contract_schema and contract_schema != self.canonical_schema():
            raise CatalogInvariantError("table_contract.physical.schema must match physical_schema")
        contract_name = physical.get("table_name")
        if contract_name and contract_name != table_name:
            raise CatalogInvariantError(
                "table_contract.physical.table_name must match physical_table_name"
            )
        if self.time_index is not None:
            self.time_index.normalized_layout()


def namespace_name(name: object) -> str:
    """The declared name as a schema, or a refusal the API answers with (ADR 0042)."""
    try:
        return clean_namespace_name(name)
    except NamespaceNameError as exc:
        raise CatalogInvariantError(str(exc)) from exc


def assert_provisioning_transition(current: str, target: str) -> None:
    if current == target:
        return
    if current == "reserved" and target == "active":
        return
    raise CatalogInvariantError(f"Invalid provisioning transition: {current} -> {target}")
