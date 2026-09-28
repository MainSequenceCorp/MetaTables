"""Internal catalog commands; callers own the SQL transaction and authorization."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from api.backend.contracts.table_contracts import normalize_table_contract
from api.backend.domain.catalog_rules import (
    CatalogInvariantError,
    TableRegistration,
    normalize_namespace_name,
)
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import (
    EnvironmentPolicy,
    MetaTable,
    Namespace,
    TimeIndexTable,
    utc_now,
)
from api.backend.persistence.projections import (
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
        organization_uid: UUID,
        environment_uid: UUID,
        name: str,
        description: str | None = None,
    ) -> tuple[Namespace, bool]:
        normalized = normalize_namespace_name(name)
        lock_environment(self.session, environment_uid)
        existing = self.session.scalar(
            select(Namespace).where(
                Namespace.environment_uid == environment_uid,
                Namespace.name == normalized,
            )
        )
        if existing is not None:
            if existing.organization_uid != organization_uid:
                raise CatalogInvariantError("Namespace Environment belongs to another Organization")
            return existing, False
        namespace = Namespace(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            name=normalized,
            description=description,
        )
        self.session.add(namespace)
        self.session.flush()
        return namespace, True

    def rename_namespace(
        self, *, namespace_uid: UUID, organization_uid: UUID, environment_uid: UUID, name: str
    ) -> Namespace:
        lock_environment(self.session, environment_uid)
        namespace = self.session.get(Namespace, namespace_uid, with_for_update=True)
        if (
            namespace is None
            or namespace.organization_uid != organization_uid
            or namespace.environment_uid != environment_uid
        ):
            raise CatalogInvariantError("Namespace does not exist in the requested Environment")
        namespace.name = normalize_namespace_name(name)
        self.session.flush()
        return namespace

    def delete_namespace(
        self, *, namespace_uid: UUID, organization_uid: UUID, environment_uid: UUID
    ) -> int:
        """Remove a Namespace; the catalog FK unassigns its tables, not their data."""
        lock_environment(self.session, environment_uid)
        namespace = self.session.get(Namespace, namespace_uid, with_for_update=True)
        if (
            namespace is None
            or namespace.organization_uid != organization_uid
            or namespace.environment_uid != environment_uid
        ):
            raise CatalogInvariantError("Namespace does not exist in the requested Environment")
        assigned_count = len(
            list(
                self.session.scalars(
                    select(MetaTable.uid).where(MetaTable.namespace_uid == namespace_uid)
                )
            )
        )
        self.session.delete(namespace)
        self.session.flush()
        return assigned_count

    def register_table(self, registration: TableRegistration) -> MetaTable:
        registration.validate()
        lock_environment(self.session, registration.environment_uid)
        normalized_contract = None
        foreign_key_targets = []
        if registration.table_contract:
            normalized_contract = normalize_table_contract(
                registration.table_contract,
                management_mode=registration.management_mode,
            )
            foreign_key_targets = resolved_foreign_key_targets(
                self.session,
                organization_uid=registration.organization_uid,
                data_source_uid=registration.data_source_uid,
                contract=normalized_contract,
            )
        if registration.namespace_uid is not None:
            namespace = self.session.get(Namespace, registration.namespace_uid)
            if namespace is None:
                raise CatalogInvariantError("Namespace does not exist")
            if (
                namespace.organization_uid != registration.organization_uid
                or namespace.environment_uid != registration.environment_uid
            ):
                raise CatalogInvariantError("Namespace must belong to the table Environment")

        environment_policy = self.session.get(EnvironmentPolicy, registration.environment_uid)
        if (
            environment_policy is not None
            and environment_policy.organization_uid != registration.organization_uid
        ):
            raise CatalogInvariantError("Environment policy belongs to another Organization")
        protected = registration.schema_management_mode == "alembic_managed" or bool(
            environment_policy and environment_policy.protect_meta_tables_from_deletion
        )
        table = MetaTable(
            organization_uid=registration.organization_uid,
            environment_uid=registration.environment_uid,
            data_source_uid=registration.data_source_uid,
            namespace_uid=registration.namespace_uid,
            identifier=registration.normalized_identifier(),
            description=registration.description,
            kind=registration.kind,
            management_mode=registration.management_mode,
            schema_management_mode=registration.schema_management_mode,
            provisioning_status=registration.provisioning_status,
            physical_schema=registration.canonical_schema(),
            physical_table_name=registration.physical_table_name.strip(),
            table_contract=normalized_contract or {},
            protect_from_deletion=protected,
            migration_package=registration.migration_package,
            migration_namespace=registration.migration_namespace,
            migration_provider_key=registration.effective_migration_provider_key(),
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
        if registration.namespace_uid is not None:
            GrantRepository(self.session).apply_namespace_grants_to_table(
                table_uid=table.uid,
                namespace_uid=registration.namespace_uid,
                organization_uid=registration.organization_uid,
                environment_uid=registration.environment_uid,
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
            if (
                namespace.organization_uid != table.organization_uid
                or namespace.environment_uid != table.environment_uid
            ):
                raise CatalogInvariantError("Namespace must belong to the table Environment")
        lock_environment(self.session, table.environment_uid)
        table.namespace_uid = namespace_uid
        self.session.flush()
        if namespace_uid is not None:
            GrantRepository(self.session).apply_namespace_grants_to_table(
                table_uid=table_uid,
                namespace_uid=namespace_uid,
                organization_uid=table.organization_uid,
                environment_uid=table.environment_uid,
            )
        return table

    def set_environment_protection(
        self,
        *,
        organization_uid: UUID,
        environment_uid: UUID,
        protected: bool,
    ) -> EnvironmentPolicy:
        lock_environment(self.session, environment_uid)
        policy = self.session.get(EnvironmentPolicy, environment_uid, with_for_update=True)
        if policy is None:
            policy = EnvironmentPolicy(
                environment_uid=environment_uid,
                organization_uid=organization_uid,
                protect_meta_tables_from_deletion=protected,
            )
            self.session.add(policy)
            self.session.flush()
            was_protected = False
        else:
            if policy.organization_uid != organization_uid:
                raise CatalogInvariantError("Environment policy belongs to another Organization")
            was_protected = policy.protect_meta_tables_from_deletion
            policy.protect_meta_tables_from_deletion = protected
            policy.updated_at = utc_now()
        if protected and not was_protected:
            self.session.execute(
                update(MetaTable)
                .where(
                    MetaTable.environment_uid == environment_uid,
                    MetaTable.organization_uid == organization_uid,
                )
                .values(protect_from_deletion=True)
            )
        self.session.flush()
        return policy
