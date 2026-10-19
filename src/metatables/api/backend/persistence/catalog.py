"""Internal catalog commands; callers own the SQL transaction and authorization."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.contracts.table_contracts import normalize_table_contract
from metatables.api.backend.domain.catalog_rules import (
    CatalogInvariantError,
    TableRegistration,
    normalize_namespace_name,
)
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import (
    MetaTable,
    Namespace,
    TimeIndexTable,
)
from metatables.api.backend.persistence.projections import (
    materialize_contract_projection,
    resolved_foreign_key_targets,
)


class CatalogRepository:
    """Single-catalog operations, with no HTTP or physical DataSource access.

    The caller must wrap changes in a session transaction. A successful flush
    does not mean that any physical DDL has been performed.
    """

    def __init__(self, session: Session):
        self.session = session

    def get_or_create_namespace(
        self,
        *,
        name: str,
        description: str | None = None,
        created_by_workload_uid=None,
    ) -> tuple[Namespace, bool]:
        normalized = normalize_namespace_name(name)
        lock_catalog(self.session)
        existing = self.session.scalar(
            select(Namespace).where(
                Namespace.name == normalized,
            )
        )
        if existing is not None:
            return existing, False
        namespace = Namespace(
            name=normalized,
            description=description,
            created_by_workload_uid=created_by_workload_uid,
        )
        self.session.add(namespace)
        self.session.flush()
        return namespace, True

    def rename_namespace(
        self, *, namespace_uid: UUID, name: str
    ) -> Namespace:
        lock_catalog(self.session)
        namespace = self.session.get(Namespace, namespace_uid, with_for_update=True)
        if (
            namespace is None
        ):
            raise CatalogInvariantError("Namespace does not exist in the catalog")
        namespace.name = normalize_namespace_name(name)
        self.session.flush()
        return namespace

    def delete_namespace(
        self, *, namespace_uid: UUID
    ) -> int:
        """Remove a Namespace; the catalog FK unassigns its tables, not their data."""
        lock_catalog(self.session)
        namespace = self.session.get(Namespace, namespace_uid, with_for_update=True)
        if (
            namespace is None
        ):
            raise CatalogInvariantError("Namespace does not exist in the catalog")
        assigned = list(
            self.session.scalars(
                select(MetaTable.uid).where(MetaTable.namespace_uid == namespace_uid)
            )
        )
        from metatables.api.backend.search.index import mark_search_documents
        mark_search_documents(self.session, assigned)
        assigned_count = len(assigned)
        self.session.delete(namespace)
        self.session.flush()
        return assigned_count

    def register_table(self, registration: TableRegistration) -> MetaTable:
        registration.validate()
        from metatables.api.backend.persistence.models import Base
        if registration.physical_table_name.strip().lower() in set(Base.metadata.tables) | {"metatables_catalog_version"}:
            raise CatalogInvariantError("Physical table name is reserved for MetaTables system tables")
        schema = registration.canonical_schema().lower()
        name = registration.physical_table_name.strip().lower()
        if schema.startswith("pg_") or schema in {"information_schema", "sys"} or name.startswith("sqlite_"):
            raise CatalogInvariantError("Database system relations cannot be registered")
        lock_catalog(self.session)
        normalized_contract = None
        foreign_key_targets = []
        if registration.table_contract:
            normalized_contract = normalize_table_contract(
                registration.table_contract,
                management_mode=registration.management_mode,
            )
            foreign_key_targets = resolved_foreign_key_targets(
                self.session,
                data_source_uid=registration.data_source_uid,
                contract=normalized_contract,
            )
        if registration.namespace_uid is not None:
            namespace = self.session.get(Namespace, registration.namespace_uid)
            if namespace is None:
                raise CatalogInvariantError("Namespace does not exist")

        protected = registration.schema_management_mode == "alembic_managed"
        table = MetaTable(
            data_source_uid=registration.data_source_uid,
            namespace_uid=registration.namespace_uid,
            identifier=registration.normalized_identifier(),
            description=registration.description,
            kind=registration.kind,
            management_mode=registration.management_mode,
            schema_management_mode=registration.schema_management_mode,
            provisioning_status=registration.provisioning_status,
            physical_schema=registration.canonical_schema(),
            physical_table_name=registration.physical_table_name if registration.management_mode == "external_registered" else registration.physical_table_name.strip(),
            table_contract=normalized_contract or {},
            protect_from_deletion=protected,
            migration_package=registration.migration_package,
            migration_namespace=registration.migration_namespace,
            migration_provider_key=registration.effective_migration_provider_key(),
            created_by_user_uid=registration.created_by_user_uid,
        )
        self.session.add(table)
        self.session.flush()
        if normalized_contract is not None:
            materialize_contract_projection(
                self.session,
                table=table,
                contract=normalized_contract,
                foreign_key_targets=foreign_key_targets,
            )

        if registration.time_index is not None:
            time_index = registration.time_index
            self.session.add(
                TimeIndexTable(
                    meta_table_uid=table.uid,
                    time_index_name=time_index.time_index_name,
                    index_names=list(time_index.index_names),
                    storage_layout=time_index.normalized_layout(),
                    cadence=time_index.cadence,
                )
            )
            self.session.flush()
        return table

    def assign_namespace(self, *, table_uid: UUID, namespace_uid: UUID | None) -> MetaTable:
        table = self.session.get(MetaTable, table_uid)
        if table is None:
            raise CatalogInvariantError("MetaTable does not exist")
        if namespace_uid is not None:
            namespace = self.session.get(Namespace, namespace_uid)
            if namespace is None:
                raise CatalogInvariantError("Namespace does not exist")
        lock_catalog(self.session)
        table.namespace_uid = namespace_uid
        self.session.flush()

        return table
