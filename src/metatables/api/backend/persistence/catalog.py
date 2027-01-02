"""Internal catalog commands; callers own the SQL transaction and authorization."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.contracts.table_contracts import normalize_table_contract
from metatables.api.backend.domain.catalog_rules import (
    CatalogInvariantError,
    TableRegistration,
)
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import (
    DataSource,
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

    def runtime_source_uid(self) -> UUID:
        """The DataSource whose database holds this catalog and every managed table."""
        uid = self.session.scalar(select(DataSource.uid).where(DataSource.is_runtime.__eq__(True)))
        if uid is None:
            raise CatalogInvariantError("No runtime DataSource is registered.")
        return uid

    def namespace_named(self, *, data_source_uid: UUID, name: str) -> Namespace | None:
        return self.session.scalar(select(Namespace).where(
            Namespace.data_source_uid == data_source_uid, Namespace.name == name))

    def get_or_create_namespace(
        self,
        *,
        data_source_uid: UUID,
        name: str,
        description: str | None = None,
        container: str = "none",
        created_by_workload_uid=None,
    ) -> tuple[Namespace, bool]:
        """The row for ``name`` as the catalog stores it; no schema is created here."""
        lock_catalog(self.session)
        existing = self.namespace_named(data_source_uid=data_source_uid, name=name)
        if existing is not None:
            return existing, False
        namespace = Namespace(
            data_source_uid=data_source_uid,
            name=name,
            description=description,
            container=container,
            created_by_workload_uid=created_by_workload_uid,
        )
        self.session.add(namespace)
        self.session.flush()
        return namespace, True

    def register_table(self, registration: TableRegistration) -> MetaTable:
        registration.validate()
        from metatables.api.backend.persistence.models import Base
        schema = registration.canonical_schema().lower()
        # An application may have its own ``ledger.credential``: the catalog's is in no namespace.
        in_namespace = registration.namespace_uid is not None and schema != "metatables"
        if not in_namespace and registration.physical_table_name.strip().lower() in (
                set(Base.metadata.tables) | {"metatables_catalog_version"}):
            raise CatalogInvariantError("Physical table name is reserved for MetaTables system tables")
        name = registration.physical_table_name.strip().lower()
        if schema.startswith("pg_") or schema.strip() in {"auto_ontology", "information_schema", "sys", "mysql", "performance_schema"} or name.startswith("sqlite_"):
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
            if namespace is None or namespace.data_source_uid != registration.data_source_uid:
                raise CatalogInvariantError("Namespace does not exist in the table's DataSource")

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
