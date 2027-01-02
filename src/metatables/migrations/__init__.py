from __future__ import annotations

import importlib
import json
import logging
import pathlib
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from mainsequence.client.exceptions import ConflictError

from metatables.contracts.namespaces import (
    is_default_schema,
    qualified_name,
    relation_filters,
    sqlite_table_name,
)
from metatables.contracts.time_index_profile import profile_is_stale
from metatables.models.data_source import DataSource, get_session_data_source, operation_data_source
from metatables.models.meta_table import MetaTable
from metatables.models.namespace import Namespace
from metatables.models.payloads import (
    AlembicManagementRequest,
    ManagedMetaTableFinalizeRequest,
    ManagedMetaTableFinalizeResponse,
    ManagedMetaTableFinalizeTableResult,
    MetaTableContract,
    MetaTablePhysicalContract,
    MetaTableRegistrationRequest,
    SchemaManagementRequest,
)
from metatables.models.sqlalchemy_contracts import (
    PlatformManagedMetaTable,
    PlatformTimeIndexMetaTable,
    _ensure_time_index_unique_grain_index,
    _normalize_table_default_schema,
    _physical_identity_from_metatable,
    _physical_identity_from_model,
    _resolve_model_data_source_uid,
    _resolve_table,
    _resolve_time_index_name,
    _resolve_time_index_names,
    _schema_of_namespace,
    _table_name,
    _validate_time_index_contract,
    platform_managed_migration_registration_context,
    resolve_concept,
    resolve_metatable_identifier,
)
from metatables.models.time_index import TimeIndexMetaTable

from .alembic import (
    build_alembic_version_metatable,
    build_metatable_migration_provider,
    metadata_for_models,
    namespace_version_location,
    namespace_version_slug,
)
from .branch_access import normalize_branch_access
from .env import run_mainsequence_alembic_env
from .registry import build_metatable_model_registry
from .scaffold import (
    MigrationScaffoldFile,
    MigrationScaffoldResult,
    scaffold_migration_package,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .renames import Revisions

DEFAULT_ALEMBIC_VERSION_IDENTIFIER = "alembic_version"
DEFAULT_ALEMBIC_VERSION_NAMESPACE = "mainsequence.migrations"
DEFAULT_ALEMBIC_VERSION_TABLE_NAME = "alembic_version"
DEFAULT_ALEMBIC_VERSION_COLUMN_NAME = "version_num"
DEFAULT_ALEMBIC_PROVIDER_REFERENCE = "mainsequence_migrations:migration"
# Each finalize-managed request holds the catalog lock and must finish within the
# hosted request limit, so a provider is finalized this many tables at a time.
FINALIZE_BATCH_SIZE = 10


@dataclass(slots=True)
class PreparedAlembicMetaTableMigration:
    data_source_uid: str
    meta_table_uids: list[str]
    reserved_tables: list[MetaTable] = field(default_factory=list)
    owner_role_name: str | None = None
    # Tables whose absence finalization may accept: removed models and tables this run dropped.
    removed_meta_table_uids: list[str] = field(default_factory=list)
    # Tables this run's revisions renamed: uid -> (catalog name, new name) (ADR 0037).
    renamed_tables: dict[str, tuple[str, str]] = field(default_factory=dict)
    # Columns this run's revisions renamed: uid -> {old name: new name}.
    renamed_columns: dict[str, dict[str, str]] = field(default_factory=dict)
    # Stale time-index profiles finalization corrects: uid -> the time and index columns
    # the profile names, under their names after this run, and the model's (ADR 0039).
    corrected_time_indexes: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    # Reserved, never finalized MetaTables of a new name that a rename now gives to the
    # old table; finalization deletes them, so they are neither finalized nor removed.
    superseded_meta_table_uids: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class AlembicMetaTableCatalogRefreshContext:
    package: str
    migration_namespace: str
    registered_metatables: list[MetaTable]
    reserved_policy: Literal["reconcile"] | None = None
    metatable_models: list[type[Any]] = field(default_factory=list)


class BranchAccessRefused(RuntimeError):
    """Raised when the API refuses part of a provider's ``branch_access`` (ADR 0029).

    Finalization has already succeeded. The refused namespaces' other workloads have no
    role through the branch, so the migration fails loudly instead of leaving them refused.
    """

    def __init__(self, *, migration_provider_key: str, answer: Mapping[str, Any]) -> None:
        self.migration_provider_key = migration_provider_key
        self.answer = dict(answer)
        self.refused = [row for row in answer.get("namespaces") or () if row.get("error")]
        details = "; ".join(f"{row['namespace']}: {row['error'].get('detail')}" for row in self.refused)
        super().__init__(
            f"MetaTables refused branch access declared by provider {migration_provider_key}: {details}")


class BranchAccessConflict(RuntimeError):
    """Raised before a provider sends a ``branch_access`` that differs from the one another
    provider already sent from this process (ADR 0029).

    A declaration replaces the branch's whole set, so two providers of one migration Job
    with different mappings would each remove the other's namespaces on every deployment.
    Nothing is sent: give every provider of the repository the same mapping.
    """

    def __init__(self, *, migration_provider_key: str, declared: Mapping[str, str],
                 other_provider_key: str, other: Mapping[str, str]) -> None:
        self.migration_provider_key = migration_provider_key
        self.declared = dict(declared)
        self.other_provider_key = other_provider_key
        self.other = dict(other)
        super().__init__(
            f"Provider {migration_provider_key} declares branch_access {self.declared}, but provider "
            f"{other_provider_key} already declared {self.other} from this process. Each declaration "
            "replaces the branch's whole set: give every provider of the repository the same "
            "branch_access, for example from one shared constant.")


# What each provider sent from this process, by provider key (ADR 0029). A migration Job runs
# every provider of its repository in one process, one after another.
_SENT_BRANCH_ACCESS: dict[str, dict[str, str]] = {}


class AlembicProviderPhysicalStateError(RuntimeError):
    """Raised when backend finalization leaves provider MetaTables reserved."""

    def __init__(
        self,
        *,
        migration_provider_key: str,
        response: ManagedMetaTableFinalizeResponse,
    ) -> None:
        self.migration_provider_key = migration_provider_key
        self.response = response
        self.missing = [
            table
            for table in response.tables
            if _finalize_table_failed(table)
        ]
        detail = ", ".join(
            (
                f"{table.identifier or table.meta_table_uid}"
                f"({table.physical_table_name or 'no-physical-table'})"
                f":status={table.provisioning_status}"
                f":physical_table_exists={table.physical_table_exists}"
                f":finalized={table.finalized}"
                + (
                    f":error={json.dumps(table.error, sort_keys=True, default=str)}"
                    if table.error not in (None, "", {})
                    else ""
                )
            )
            for table in self.missing
        )
        super().__init__(
            "Alembic provider physical state is not active after finalization "
            f"provider={migration_provider_key} "
            f"active={response.active_count} reserved={response.reserved_count} "
            f"failed={response.failed_count} missing=[{detail}]"
        )


def _normalize_optional_alembic_location(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        raise ValueError(f"AlembicMetaTableMigration {field_name} cannot be empty.")
    return text


def _normalize_alembic_version_locations(value: str | Sequence[str] | None) -> tuple[str, ...]:
    if value is None:
        return ()
    raw_locations: Sequence[str]
    if isinstance(value, str):
        raw_locations = [value]
    else:
        raw_locations = value

    locations: list[str] = []
    seen: set[str] = set()
    for raw_location in raw_locations:
        location = _normalize_optional_alembic_location(raw_location, "version_locations")
        if location is None or location in seen:
            continue
        seen.add(location)
        locations.append(location)
    if not locations:
        raise ValueError("AlembicMetaTableMigration version_locations cannot be empty.")
    return tuple(locations)


def _configure_alembic_version_locations(
    config: Any,
    version_locations: str | Sequence[str] | None,
) -> tuple[str, ...]:
    locations = _normalize_alembic_version_locations(version_locations)
    if not locations:
        return ()
    config.set_main_option("version_locations", "\n".join(locations))
    config.set_main_option("path_separator", "newline")
    return locations


class AlembicVersionMetaTable:
    """Platform-managed catalog binding for Alembic's version table.

    The platform owns the catalog lifecycle while Alembic owns the physical DDL.
    The registry is reserved before migration and finalized with its provider
    tables after Alembic creates or updates the physical relations.

    The version table is in the provider's namespace, as its other tables are: for
    ``ledger`` it is ``ledger.alembic_version`` (ADR 0042).
    """

    __alembic_version_table_name__: ClassVar[str] = DEFAULT_ALEMBIC_VERSION_TABLE_NAME
    # Needs no value: the namespace is the schema, and another one is refused.
    __alembic_version_schema__: ClassVar[str | None] = None
    __alembic_version_column_name__: ClassVar[str] = DEFAULT_ALEMBIC_VERSION_COLUMN_NAME
    __metatable_namespace__: ClassVar[str | None] = DEFAULT_ALEMBIC_VERSION_NAMESPACE
    __metatable_identifier__: ClassVar[str | None] = DEFAULT_ALEMBIC_VERSION_IDENTIFIER
    __metatable_description__: ClassVar[str | None] = "Alembic revision state table."
    __metatable__: ClassVar[MetaTable | None] = None
    __metatable_uid__: ClassVar[str | None] = None
    __metatable_data_source_uid__: ClassVar[str | None] = None

    @classmethod
    def build_registration_request(
        cls,
        *,
        migration_package: str,
        migration_namespace: str,
        migration_provider_key: str | None = None,
        data_source: DataSource | None = None,
        data_source_uid: str | None = None,
        identifier: str | None = None,
        namespace: str | None = None,
        description: str | None = None,
        labels: Sequence[str] | None = None,
        introspect: bool = False,
        table_name: str | None = None,
        schema: str | None = None,
    ) -> MetaTableRegistrationRequest:
        resolved_identifier = identifier or cls.__metatable_identifier__
        resolved_description = (
            description if description is not None else cls.__metatable_description__
        )
        resolved_table_name = (
            table_name
            or getattr(cls, "__alembic_version_table_name__", None)
            or DEFAULT_ALEMBIC_VERSION_TABLE_NAME
        )
        resolved_column_name = (
            getattr(cls, "__alembic_version_column_name__", None)
            or DEFAULT_ALEMBIC_VERSION_COLUMN_NAME
        )
        if not resolved_identifier:
            raise ValueError("AlembicVersionMetaTable requires a MetaTable identifier.")
        resolved_schema = cls.version_schema(namespace=namespace, schema=schema)
        if not resolved_schema:
            raise ValueError("AlembicVersionMetaTable requires a MetaTable namespace.")

        resolved_data_source_uid = _resolve_model_data_source_uid(
            cls,
            data_source=data_source,
            data_source_uid=data_source_uid,
        )

        return MetaTableRegistrationRequest(
            data_source_uid=resolved_data_source_uid,
            physical_schema=resolved_schema,
            management_mode="platform_managed",
            identifier=resolved_identifier,
            namespace=resolved_schema,
            description=resolved_description,
            labels=list(labels or []),
            introspect=introspect,
            schema_management=SchemaManagementRequest(
                mode="alembic_managed",
                alembic=AlembicManagementRequest(
                    package=migration_package,
                    migration_namespace=migration_namespace,
                    provider_key=migration_provider_key,
                    alembic_version_meta_table_uid=None,
                    revision=None,
                ),
            ),
            table_contract=MetaTableContract(
                physical=MetaTablePhysicalContract(
                    schema_=resolved_schema,
                    table_name=resolved_table_name,
                ),
                columns=[
                    {
                        "name": resolved_column_name,
                        "data_type": "string",
                        "backend_type": "VARCHAR",
                        "nullable": False,
                        "primary_key": True,
                    }
                ],
                constraints=[],
                authoring={
                    "owner": "alembic",
                    "schema": resolved_schema,
                    "version_table": resolved_table_name,
                },
            ),
        )

    @classmethod
    def register(
        cls,
        *,
        migration_package: str,
        migration_namespace: str,
        migration_provider_key: str | None = None,
        data_source: DataSource | None = None,
        data_source_uid: str | None = None,
        timeout: int | float | tuple[float, float] | None = None,
        on_reserved: Callable[[type[Any], Any], Any] | None = None,
        **kwargs: Any,
    ) -> MetaTable:
        request = cls.build_registration_request(
            migration_package=migration_package,
            migration_namespace=migration_namespace,
            migration_provider_key=migration_provider_key,
            data_source=data_source,
            data_source_uid=data_source_uid,
            **kwargs,
        )
        rows = MetaTable.bulk_create(
            [
                _collection_create_row_from_registration_request(
                    request,
                    migration_package=migration_package,
                    migration_namespace=migration_namespace,
                    migration_provider_key=migration_provider_key,
                    alembic_version_meta_table_uid=None,
                    alembic_revision=None,
                )
            ],
            timeout=timeout,
        )
        if len(rows) != 1:
            raise RuntimeError(
                "Alembic registry reservation returned an unexpected row count; "
                f"expected 1, got {len(rows)}."
            )
        meta_table = rows[0]
        _validate_alembic_registry_catalog_state(
            meta_table,
            request=request,
            migration_package=migration_package,
            migration_namespace=migration_namespace,
            migration_provider_key=migration_provider_key,
        )
        _validate_metatable_runtime_data_source(
            meta_table,
            data_source_uid=request.data_source_uid,
        )
        if on_reserved is not None:
            on_reserved(cls, meta_table)
        cls._bind_meta_table(meta_table)
        return meta_table

    @classmethod
    def _bind_meta_table(cls, meta_table: MetaTable) -> MetaTable:
        cls.__metatable_uid__ = str(meta_table.uid)
        cls.__metatable__ = meta_table
        cls.__metatable_data_source_uid__ = str(meta_table.data_source_uid)
        return meta_table

    @classmethod
    def get_meta_table(cls) -> MetaTable | None:
        return cls.__metatable__

    @classmethod
    def get_meta_table_uid(cls) -> str | None:
        return cls.__metatable_uid__

    @classmethod
    def get_data_source_uid(cls) -> str | None:
        return cls.__metatable_data_source_uid__

    @classmethod
    def version_schema(cls, *, namespace: str | None = None, schema: str | None = None) -> str | None:
        """The schema the version table is in: the provider's namespace."""
        return _schema_of_namespace(
            namespace or cls.__metatable_namespace__, schema or cls.__alembic_version_schema__,
            where=cls.__qualname__)

    @classmethod
    def alembic_table_path(cls) -> str:
        return qualified_name(cls.version_schema(), cls.__alembic_version_table_name__)


@dataclass(slots=True)
class AlembicMetaTableMigration:
    """Single Alembic-backed migration provider for CodeRepository MetaTables."""

    package: str
    migration_namespace: str
    script_location: str
    target_metadata: Any
    alembic_registry: type[AlembicVersionMetaTable]
    version_locations: str | Sequence[str] | None = None
    version_path: str | None = None
    metatable_models: Sequence[type[Any]] = field(default_factory=tuple)
    supported_dialects: tuple[str, ...] = ("postgresql", "sqlite")
    after_register_metatables: Callable[[AlembicMetaTableCatalogRefreshContext], Any] | None = None
    include_name_hook: Any | None = None
    include_object_hook: Any | None = None
    # Namespace name -> role for every workload of the code repository branch this
    # migration runs on (ADR 0029). Sent after each finalization; it replaces the branch's
    # previous declaration, so every provider of a repository declares the same one. None
    # declares nothing and changes nothing. ``build_metatable_migration_provider`` and the
    # scaffold pass it here.
    branch_access: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        if not self.package:
            raise ValueError("AlembicMetaTableMigration requires package.")
        if not self.migration_namespace:
            raise ValueError("AlembicMetaTableMigration requires migration_namespace.")
        if not self.script_location:
            raise ValueError("AlembicMetaTableMigration requires script_location.")
        if not issubclass(self.alembic_registry, AlembicVersionMetaTable):
            raise TypeError("alembic_registry must be an AlembicVersionMetaTable subclass.")
        if self.after_register_metatables is not None and not callable(
            self.after_register_metatables
        ):
            raise TypeError("after_register_metatables must be callable when provided.")
        self.branch_access = normalize_branch_access(self.branch_access)
        self.resolved_version_locations()
        self.resolved_version_path()
        _normalize_provider_default_schemas(self.metatable_models)
        _ensure_provider_time_index_grain_indexes(self.metatable_models)

    @property
    def alembic_version_table(self) -> str:
        return self.alembic_registry.alembic_table_path()

    @property
    def migration_provider_key(self) -> str:
        return f"{self.package}:{self.migration_namespace}"

    @property
    def version_table(self) -> str:
        return self.alembic_registry.__alembic_version_table_name__

    @property
    def version_table_schema(self) -> str | None:
        return self.alembic_registry.version_schema()

    def resolved_version_locations(self) -> tuple[str, ...]:
        return _normalize_alembic_version_locations(self.version_locations)

    def resolved_version_path(self) -> str | None:
        explicit = _normalize_optional_alembic_location(self.version_path, "version_path")
        if explicit is not None:
            return explicit
        locations = self.resolved_version_locations()
        if len(locations) == 1:
            return locations[0]
        if len(locations) > 1:
            raise ValueError(
                "AlembicMetaTableMigration with multiple version_locations requires "
                "an explicit version_path for revision generation."
            )
        return None

    def require_autogenerate_target(self) -> None:
        """Refuse to autogenerate from an empty target, unless a name hook declares the scope."""
        if self.include_name_hook is None and not _metadata_tables(self.target_metadata):
            raise RuntimeError(
                f"Refusing to autogenerate for provider {self.migration_provider_key}: its "
                "target_metadata holds no table. Import or define its models before authoring. "
                "Models on another declarative base need that base's metadata as the target, or "
                "metadata_for_models(models). For a revision written by hand, such as the drop "
                "of the provider's last table, use --no-autogenerate."
            )

    def include_schema(self, name: str | None) -> bool:
        """Whether autogenerate reads a schema: only those of the provider's own tables (ADR 0042)."""
        own = {None if is_default_schema(schema) else schema for schema in (
            self.version_table_schema, *(table.schema for table in _metadata_tables(self.target_metadata)))}
        return (None if is_default_schema(name) else name) in own

    def include_name(self, name: str | None, type_: str, parent_names: dict[str, Any]) -> bool:
        if type_ == "schema" and not self.include_schema(name):
            return False
        if self.include_name_hook is not None:
            return bool(self.include_name_hook(name, type_, parent_names))
        if type_ != "table":
            return True
        schema = parent_names.get("schema_name") if parent_names else None
        # Alembic passes no schema for the default one, which the target may also name, so
        # only the name can be matched there. include_object excludes any namesake.
        return any(
            table.name == name and schema in (None, table.schema)
            for table in _metadata_tables(self.target_metadata)
        )

    def include_object(
        self,
        object_: Any,
        name: str | None,
        type_: str,
        reflected: bool,
        compare_to: Any,
    ) -> bool:
        if self.include_name_hook is None and type_ == "table" and reflected and compare_to is None:
            # Alembic found no target table with this schema and name, so it would write a
            # drop_table. The table is not this provider's to drop (MetaTables #125).
            return False
        if self.include_object_hook is not None:
            return bool(self.include_object_hook(object_, name, type_, reflected, compare_to))
        return self.include_name(name, type_, {"schema_name": getattr(object_, "schema", None)})

    def _schema_management_request(
        self,
        *,
        alembic_version_meta_table_uid: str | None = None,
        revision: str | None = None,
    ) -> SchemaManagementRequest:
        return SchemaManagementRequest(
            mode="alembic_managed",
            alembic=AlembicManagementRequest(
                package=self.package,
                migration_namespace=self.migration_namespace,
                provider_key=self.migration_provider_key,
                alembic_version_meta_table_uid=alembic_version_meta_table_uid,
                revision=revision,
            ),
        )

    def register_alembic_registry(
        self,
        *,
        data_source: DataSource | None = None,
        data_source_uid: str | None = None,
        timeout: int | float | tuple[float, float] | None = None,
        on_metatable_reserved: Callable[[type[Any], Any], Any] | None = None,
    ) -> MetaTable:
        return self.alembic_registry.register(
            migration_package=self.package,
            migration_namespace=self.migration_namespace,
            migration_provider_key=self.migration_provider_key,
            data_source=data_source,
            data_source_uid=data_source_uid,
            timeout=timeout,
            on_reserved=on_metatable_reserved,
        )

    def ensure_alembic_registry(
        self,
        *,
        data_source: DataSource | None = None,
        data_source_uid: str | None = None,
        timeout: int | float | tuple[float, float] | None = None,
        on_metatable_reserved: Callable[[type[Any], Any], Any] | None = None,
    ) -> MetaTable:
        request = self.alembic_registry.build_registration_request(
            migration_package=self.package,
            migration_namespace=self.migration_namespace,
            migration_provider_key=self.migration_provider_key,
            data_source=data_source,
            data_source_uid=data_source_uid,
        )
        existing = _find_existing_alembic_registry(
            request,
            migration_package=self.package,
            migration_namespace=self.migration_namespace,
            migration_provider_key=self.migration_provider_key,
            timeout=timeout,
        )
        if existing is not None:
            return self._bind_alembic_registry(
                existing,
                on_metatable_reserved=on_metatable_reserved,
            )

        try:
            return self.register_alembic_registry(
                data_source_uid=request.data_source_uid,
                timeout=timeout,
                on_metatable_reserved=on_metatable_reserved,
            )
        except ConflictError:
            # Another process may have created the same registry after our
            # preflight. Reuse it only after the complete compatibility check.
            existing = _find_existing_alembic_registry(
                request,
                migration_package=self.package,
                migration_namespace=self.migration_namespace,
                migration_provider_key=self.migration_provider_key,
                timeout=timeout,
            )
            if existing is None:
                raise
            return self._bind_alembic_registry(
                existing,
                on_metatable_reserved=on_metatable_reserved,
            )

    def _bind_alembic_registry(
        self,
        meta_table: MetaTable,
        *,
        on_metatable_reserved: Callable[[type[Any], Any], Any] | None,
    ) -> MetaTable:
        self.alembic_registry._bind_meta_table(meta_table)
        if on_metatable_reserved is not None:
            on_metatable_reserved(self.alembic_registry, meta_table)
        return meta_table

    def sync_metatable_catalog(
        self,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        create_table: bool = False,
        on_metatable_registered: Callable[[type[Any], Any], Any] | None = None,
        reserved_policy: Literal["reconcile"] | None = None,
    ) -> list[MetaTable]:
        registered: list[MetaTable] = []
        with operation_data_source():
            data_source_uid = self._resolve_provider_data_source_uid()
            _validate_provider_runtime_data_source(data_source_uid=data_source_uid)
        schema_management = self._schema_management_request(
            alembic_version_meta_table_uid=self.alembic_registry.get_meta_table_uid(),
        )
        with platform_managed_migration_registration_context():
            for model in self.metatable_models:
                request = model.build_registration_request(
                    data_source_uid=data_source_uid,
                    provisioning={"create_table": create_table, "if_not_exists": True},
                    schema_management=schema_management,
                )
                meta_table_cls = _metatable_resource_class_for_model(model)
                meta_table = meta_table_cls.register(request, timeout=timeout)
                _validate_metatable_runtime_data_source(
                    meta_table, data_source_uid=data_source_uid
                )
                if on_metatable_registered is not None:
                    on_metatable_registered(model, meta_table)
                _bind_model_to_existing_metatable(model, meta_table)
                registered.append(meta_table)
        if self.after_register_metatables is not None:
            self.after_register_metatables(
                AlembicMetaTableCatalogRefreshContext(
                    package=self.package,
                    migration_namespace=self.migration_namespace,
                    registered_metatables=registered,
                    reserved_policy=reserved_policy,
                    metatable_models=list(self.metatable_models),
                )
            )
        return registered

    def refresh_metatable_catalog(
        self,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        on_metatable_registered: Callable[[type[Any], Any], Any] | None = None,
    ) -> list[Any]:
        return self.sync_metatable_catalog(
            timeout=timeout,
            create_table=False,
            on_metatable_registered=on_metatable_registered,
            reserved_policy="reconcile",
        )

    def finalize_metatable_catalog(
        self,
        *,
        prepared: PreparedAlembicMetaTableMigration | None = None,
        alembic_revision: str | None = None,
        timeout: int | float | tuple[float, float] | None = None,
        on_metatable_finalized: Callable[[type[Any], Any], Any] | None = None,
        on_metatable_finalize_status: Callable[[str], Any] | None = None,
    ) -> ManagedMetaTableFinalizeResponse:
        prepared = prepared or self.prepare_for_alembic(timeout=timeout)
        registry_uid = self.alembic_registry.get_meta_table_uid()
        if registry_uid in (None, ""):
            raise RuntimeError(
                "Cannot finalize an Alembic MetaTable provider without its managed "
                "Alembic registry root. Reserve the registry before finalization."
            )
        removed = set(prepared.removed_meta_table_uids)
        renamed = prepared.renamed_tables
        # Removed and renamed tables go right after the root: until then a dropped table
        # is still active, and a renamed one still has its old name, for every other
        # batch (MetaTables #109 and #192).
        finalize_meta_table_uids = list(dict.fromkeys([
            str(registry_uid),
            *(uid for uid in prepared.meta_table_uids if uid in removed),
            *(uid for uid in prepared.meta_table_uids if uid in renamed),
            *prepared.meta_table_uids,
        ]))
        # Existing bindings bypass reservation. Carry their current descriptive
        # metadata to finalization without trusting models for physical shape.
        authored_metadata = {}
        time_index_profiles = {}
        not_stored: list[str] = []
        for model in self.metatable_models:
            uid = model.get_meta_table_uid()
            if uid in (None, "") or str(uid) in removed:
                continue
            request = model.build_registration_request(data_source_uid=prepared.data_source_uid)
            contract = _collection_create_table_contract_payload(request.table_contract)
            if str(uid) in prepared.corrected_time_indexes:
                profile = contract["authoring"]["time_indexed"]
                time_index_profiles[str(uid)] = {
                    key: profile[key] for key in ("time_index_name", "index_names", "storage_layout")
                    if key in profile}
            metadata = {
                "description": request.description,
                "labels": list(request.labels or []),
                "columns": [
                    {key: column.get(key) for key in ("name", "description", "label", "logical_name", "encryption")}
                    for column in contract.get("columns") or []
                ],
            }
            if hasattr(request, "cadence"):  # only a time-index model declares one
                metadata["cadence"] = request.cadence
            changes = _changed_authored_metadata(
                _bound_meta_table_for_model(model), metadata, prepared.renamed_columns.get(str(uid)))
            concept, stored = _changed_concept(model)
            if not stored:
                not_stored.append(qualified_name(*_physical_identity_from_model(model)))
            changes.update(concept)
            if changes:
                authored_metadata[str(uid)] = changes
        if not_stored:
            message = (
                "This MetaTables API does not store concept names and example queries yet, so "
                f"those of {', '.join(not_stored)} were not saved. Upgrade the API and deploy again.")
            logger.warning(message)
            if on_metatable_finalize_status is not None:
                on_metatable_finalize_status(message)
        response = _finalize_in_batches(
            finalize_meta_table_uids,
            lambda batch: MetaTable.finalize_managed(
                ManagedMetaTableFinalizeRequest(
                    meta_table_uids=batch,
                    migration_package=self.package,
                    migration_namespace=self.migration_namespace,
                    migration_provider_key=self.migration_provider_key,
                    alembic_version_meta_table_uid=str(registry_uid),
                    alembic_revision=alembic_revision,
                    removed_meta_table_uids=[uid for uid in batch if uid in removed] or None,
                    renamed_meta_tables={
                        uid: {"from_table_name": renamed[uid][0], "table_name": renamed[uid][1]}
                        for uid in batch if uid in renamed
                    } or None,
                    renamed_columns={uid: prepared.renamed_columns[uid] for uid in batch
                                     if uid in prepared.renamed_columns} or None,
                    # Sent only to correct a stale profile: an API before 0.1.97 refuses it.
                    time_index_profiles={uid: time_index_profiles[uid] for uid in batch
                                         if uid in time_index_profiles} or None,
                    authored_metadata={uid: authored_metadata[uid] for uid in batch
                                       if uid in authored_metadata} or None,
                ),
                timeout=timeout,
                on_status=on_metatable_finalize_status,
            ),
            on_status=on_metatable_finalize_status,
        )
        if on_metatable_finalize_status is not None:
            on_metatable_finalize_status(
                "Finalize-managed response "
                f"ok={response.ok} finalized={response.finalized_count} "
                f"active={response.active_count} reserved={response.reserved_count} "
                f"failed={response.failed_count}."
            )
        finalized_by_uid = {item.meta_table_uid: item for item in response.tables}
        finalized_by_identity = {
            identity: item
            for item in response.tables
            if (identity := _finalize_result_physical_identity(item)) is not None
        }
        prepared_uid_by_model = {
            model: meta_table_uid
            for model, meta_table_uid in zip(
                self.metatable_models,
                prepared.meta_table_uids,
                strict=False,
            )
        }
        if on_metatable_finalize_status is not None:
            for item in response.tables:
                if _finalize_table_failed(item):
                    on_metatable_finalize_status(_finalize_failure_message(item))
        finalized_by_model: dict[type[Any], MetaTable] = {}
        for model in self.metatable_models:
            model_uid = str(
                prepared_uid_by_model.get(model)
                or getattr(model, "get_meta_table_uid", lambda: "")()
                or ""
            )
            item = finalized_by_uid.get(model_uid)
            if item is None:
                schema, table_name = _physical_identity_from_model(model)
                item = (finalized_by_identity.get((schema, table_name))
                        or finalized_by_identity.get(("public", sqlite_table_name(schema, table_name))))
            if item is not None and item.deleted:
                model.__metatable__ = None
                model.__metatable_uid__ = None
                if hasattr(model, "__time_index_meta_table__"):
                    model.__time_index_meta_table__ = None
                continue
            if item is not None:
                finalized_meta_table = _metatable_from_finalize_result(model, item)
                _bind_model_to_existing_metatable(model, finalized_meta_table)
                finalized_by_model[model] = finalized_meta_table
                if on_metatable_finalized is not None:
                    on_metatable_finalized(model, item)

        if not response.ok:
            raise AlembicProviderPhysicalStateError(
                migration_provider_key=self.migration_provider_key,
                response=response,
            )

        if self.after_register_metatables is not None:
            registered_metatables = []
            for model in self.metatable_models:
                if (item := finalized_by_uid.get(str(prepared_uid_by_model.get(model)))) is not None and item.deleted:
                    continue
                meta_table = finalized_by_model.get(model) or _bound_meta_table_for_model(model)
                if meta_table is None:
                    model_name = getattr(model, "__qualname__", repr(model))
                    raise RuntimeError(
                        "Cannot refresh Alembic MetaTable catalog because provider "
                        f"model {model_name} is not bound to a MetaTable after finalize."
                    )
                registered_metatables.append(meta_table)
            self.after_register_metatables(
                AlembicMetaTableCatalogRefreshContext(
                    package=self.package,
                    migration_namespace=self.migration_namespace,
                    registered_metatables=registered_metatables,
                    reserved_policy="reconcile",
                    metatable_models=list(self.metatable_models),
                )
            )
        self.declare_branch_access(timeout=timeout, on_status=on_metatable_finalize_status)
        return response

    def declare_branch_access(
        self,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        on_status: Callable[[str], Any] | None = None,
    ) -> dict[str, Any] | None:
        """Send ``branch_access`` for the caller's own branch (ADR 0029).

        A local run by a person has no branch: the API changes nothing and this reports it.
        A refused namespace raises :class:`BranchAccessRefused`. A mapping that differs from
        one another provider already sent from this process raises
        :class:`BranchAccessConflict` before anything is sent, locally too.
        """
        if self.branch_access is None:
            return None
        roles = normalize_branch_access(self.branch_access)
        for other_key, other in _SENT_BRANCH_ACCESS.items():
            if other_key != self.migration_provider_key and other != roles:
                raise BranchAccessConflict(migration_provider_key=self.migration_provider_key,
                                           declared=roles, other_provider_key=other_key, other=other)
        _SENT_BRANCH_ACCESS[self.migration_provider_key] = roles
        answer = Namespace.declare_branch_access(roles, timeout=timeout)
        if on_status is not None:
            if not answer.get("applied"):
                on_status("Branch access not declared: the caller is not a workload with a branch.")
            else:
                for row in answer.get("namespaces") or ():
                    on_status(f"Branch access {row['namespace']}={row['role']}: {row['status']}.")
                for name in answer.get("removed") or ():
                    on_status(f"Branch access removed from namespace {name}.")
        if any(row.get("error") for row in answer.get("namespaces") or ()):
            raise BranchAccessRefused(migration_provider_key=self.migration_provider_key, answer=answer)
        return answer

    def prepare_for_alembic(
        self,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        on_metatable_reservation_request: Callable[
            [Sequence[type[Any]], Sequence[Mapping[str, Any]]], Any
        ]
        | None = None,
        on_metatable_reservation_status: Callable[[str], Any] | None = None,
        on_metatable_reserved: Callable[[type[Any], Any], Any] | None = None,
        follow_renames: bool = False,
    ) -> PreparedAlembicMetaTableMigration:
        """Reserve or reuse each model's MetaTable before Alembic runs.

        With ``follow_renames``, a model whose table a pending revision renames reuses the
        MetaTable the table had under its former name (ADR 0037).
        """
        with operation_data_source():
            data_source_uid = self._resolve_provider_data_source_uid()
            _validate_provider_runtime_data_source(data_source_uid=data_source_uid)
        reserved_by_model: dict[type[Any], MetaTable] = {}
        reserved_tables: list[MetaTable] = []
        owner_role_name: str | None = None

        ordered_models = list(dict.fromkeys(self.metatable_models))
        for model in ordered_models:
            resolve_concept(model)  # a wrong declaration is refused before any DDL
        default_identifiers = {
            model: sqlite_table_name(_physical_identity_from_model(model)[0], _migration_table_name(model))
            for model in ordered_models}
        target_identities = {
            model: _migration_physical_identity(model, data_source_uid=data_source_uid)
            for model in ordered_models
        }
        with platform_managed_migration_registration_context():
            existing_by_identity = _get_metatables_by_model_physical_identity(
                ordered_models,
                data_source_uid=data_source_uid,
                timeout=timeout,
            )
            if on_metatable_reservation_status is not None:
                on_metatable_reservation_status(
                    "Found existing MetaTables by physical identity "
                    f"count={len(existing_by_identity)}."
                )
            existing_by_model = {
                model: existing_by_identity.get(target_identities[model]) for model in ordered_models
            }
            superseded: list[str] = []
            corrected: dict[str, dict[str, list[str]]] = {}
            if follow_renames:
                existing_by_model, superseded, corrected = self._follow_table_renames(
                    existing_by_model, target_identities, data_source_uid=data_source_uid,
                    timeout=timeout, on_status=on_metatable_reservation_status,
                )
            self._refuse_unwritten_renames(
                existing_by_model, target_identities, superseded=superseded,
                data_source_uid=data_source_uid, timeout=timeout,
            )
            pending_by_resource: dict[
                type[MetaTable],
                list[tuple[type[Any], dict[str, Any]]],
            ] = {}
            for model in ordered_models:
                physical_identity = target_identities[model]
                existing_meta_table = existing_by_model.get(model)
                if existing_meta_table is not None:
                    _validate_metatable_runtime_data_source(
                        existing_meta_table, data_source_uid=data_source_uid
                    )
                    if (existing_meta_table.migration_provider_key != self.migration_provider_key
                            or existing_meta_table.alembic_version_meta_table_uid != self.alembic_registry.get_meta_table_uid()):
                        raise ValueError("Existing MetaTable belongs to a different migration provider.")
                    provisioning_status = _meta_table_provisioning_status(existing_meta_table)
                    if provisioning_status in {"active", "reserved"}:
                        _bind_model_to_existing_metatable(model, existing_meta_table)
                        reserved_by_model[model] = existing_meta_table
                        if provisioning_status == "reserved":
                            reserved_tables.append(existing_meta_table)
                            if on_metatable_reservation_status is not None:
                                on_metatable_reservation_status(
                                    "Reusing existing reserved MetaTable "
                                    f"{_format_physical_identity(physical_identity)}."
                                )
                        continue
                    raise RuntimeError(
                        "Cannot prepare Alembic MetaTable reservation because "
                        f"{_format_physical_identity(physical_identity)} already exists "
                        "with unsupported "
                        f"provisioning_status={provisioning_status!r}."
                    )
                else:
                    bound_meta_table = _bound_meta_table_for_model(model)
                    if bound_meta_table is not None:
                        reserved_by_model[model] = bound_meta_table
                        continue

                request = model.build_registration_request(
                    data_source_uid=data_source_uid,
                    identifier=resolve_metatable_identifier(model) or default_identifiers[model],
                )

                resource_cls = _metatable_resource_class_for_model(model)
                pending_by_resource.setdefault(resource_cls, []).append(
                    (
                        model,
                        _collection_create_row_from_registration_request(
                            request,
                            migration_package=self.package,
                            migration_namespace=self.migration_namespace,
                            migration_provider_key=self.migration_provider_key,
                            alembic_version_meta_table_uid=(
                                self.alembic_registry.get_meta_table_uid()
                            ),
                            alembic_revision=None,
                        ),
                    )
                )

            for resource_cls, pending_items in pending_by_resource.items():
                pending_models = [model for model, _row in pending_items]
                pending_rows = [row for _model, row in pending_items]
                if on_metatable_reservation_request is not None:
                    on_metatable_reservation_request(pending_models, pending_rows)
                response_tables = resource_cls.bulk_create(
                    pending_rows,
                    timeout=timeout,
                    on_status=on_metatable_reservation_status,
                )
                if len(response_tables) != len(pending_models):
                    raise RuntimeError(
                        f"{resource_cls.__name__}.bulk_create response row count mismatch; "
                        f"requested {len(pending_models)}, got {len(response_tables)}."
                    )
                for model, reserved_meta_table in zip(
                    pending_models,
                    response_tables,
                    strict=True,
                ):
                    _validate_metatable_runtime_data_source(
                        reserved_meta_table, data_source_uid=data_source_uid
                    )
                    if on_metatable_reserved is not None:
                        on_metatable_reserved(model, reserved_meta_table)
                    _bind_model_to_existing_metatable(model, reserved_meta_table)
                    reserved_by_model[model] = reserved_meta_table
                    reserved_tables.append(reserved_meta_table)
                    item_owner_role_name = getattr(reserved_meta_table, "owner_role_name", None)
                    if item_owner_role_name not in (None, ""):
                        owner_role_name = str(item_owner_role_name)

        meta_table_uids = []
        for model in ordered_models:
            meta_table = reserved_by_model.get(model) or _bound_meta_table_for_model(model)
            if meta_table is None:
                model_name = getattr(model, "__qualname__", repr(model))
                raise RuntimeError(f"MetaTable model {model_name} was not bound after reservation.")
            uid = _meta_table_uid(meta_table)
            if uid in (None, ""):
                model_name = getattr(model, "__qualname__", repr(model))
                raise RuntimeError(f"MetaTable model {model_name} was bound without uid.")
            meta_table_uids.append(str(uid))
        return PreparedAlembicMetaTableMigration(
            data_source_uid=data_source_uid,
            meta_table_uids=list(dict.fromkeys(meta_table_uids)),
            reserved_tables=reserved_tables,
            owner_role_name=owner_role_name,
            superseded_meta_table_uids=superseded,
            corrected_time_indexes=corrected,
        )

    def revisions(self, config: Any | None = None) -> Revisions:
        """The provider's revision scripts; only their files are read, never a database."""
        from alembic.script import ScriptDirectory

        from .connection import provider_schemas
        from .renames import Revisions

        config = config or alembic_config_for_provider(self, sqlalchemy_url="sqlite://")
        on_sqlite = getattr(self.alembic_registry.get_meta_table(), "_is_on_sqlite", False)
        return Revisions(ScriptDirectory.from_config(config), self.target_metadata, config,
                         sqlite_namespaces=provider_schemas(self) if on_sqlite else ())

    def _owns(self, meta_table: MetaTable) -> bool:
        return (meta_table.migration_provider_key == self.migration_provider_key
                and str(meta_table.alembic_version_meta_table_uid or "")
                == str(self.alembic_registry.get_meta_table_uid() or ""))

    def _follow_table_renames(
        self,
        existing: dict[type[Any], MetaTable | None],
        identities: Mapping[type[Any], tuple[str, str, str]],
        *,
        data_source_uid: str,
        timeout: int | float | tuple[float, float] | None = None,
        on_status: Callable[[str], Any] | None = None,
    ) -> tuple[dict[type[Any], MetaTable | None], list[str], dict[str, dict[str, list[str]]]]:
        """Each model's MetaTable once the revisions the catalog has not seen have run (ADR 0037).

        The catalog's MetaTable of a table renamed by such a revision belongs to the model
        that declares the new name. Raises before any DDL when a revision renames a table
        to a name no model declares, or when the replay cannot tell whether a table the
        models no longer declare was renamed to one they newly declare.

        Also returns the reserved, never finalized MetaTables of new names that a rename
        gives to an existing table, as authoring against a database reserves them, and the
        stale time-index profiles finalization is to correct.
        """
        from .history import schema_key as _schema_key
        from .renames import follow, former_names, unfollowed
        from .renames import recorded_heads as _recorded

        revisions = self.revisions()
        heads = revisions.heads
        registry = self.alembic_registry.get_meta_table()
        recorded = {_recorded(getattr(registry, "alembic_revision", None))}
        recorded |= {_recorded(row.alembic_revision) for row in existing.values() if row is not None}
        if all(row is not None for row in existing.values()) and recorded == {heads}:
            # Every table finalized at the heads: nothing is pending.
            return existing, [], self._check_time_index_columns(existing)
        events = revisions.events(revisions.applied(heads) or ())
        if not events:
            return existing, [], self._check_time_index_columns(existing)
        model_by_name = {(_schema_key(schema), name): model
                         for model, (_source, schema, name) in identities.items()}

        def fate(row: MetaTable):
            return follow(events, *row.relation, revisions.between(row.alembic_revision, heads))

        claimed, superseded = dict(existing), []
        for model, row in existing.items():
            if row is None or not self._owns(row):
                continue
            _source, schema, name = identities[model]
            later = fate(row)
            if later.lost is None and later.name not in (None, name):
                other = model_by_name.get((_schema_key(schema), later.name))
                old = qualified_name(schema, name)
                raise ValueError(
                    f"Revision {later.revision} renames {old} to {qualified_name(schema, later.name)}, "
                    f"but the provider {self.migration_provider_key} still declares a model for {old}. "
                    + ("A renamed table keeps its MetaTable, so a new table with the old name must "
                       "be released after the rename." if other is not None else
                       f"Rename the model's table to {later.name} as well.")
                )
        former: dict[type[MetaTable], list[tuple[str, str, str]]] = {}
        for model, (_source, schema, name) in identities.items():
            for old in former_names(events, schema, name):
                former.setdefault(_metatable_resource_class_for_model(model), []).append(
                    (data_source_uid, schema, old))
        for meta_table_cls, former_identities in former.items():
            found = _get_metatables_by_physical_identity(
                former_identities, timeout=timeout, meta_table_cls=meta_table_cls)
            for (_source, schema, old), row in found.items():
                if not self._owns(row):
                    continue
                later = fate(row)
                model = model_by_name.get((_schema_key(schema), later.name))
                if later.lost is not None or model is None:
                    continue
                holder = claimed[model]
                old, new_name = qualified_name(schema, old), qualified_name(schema, later.name)
                if holder is not None and str(holder.uid) != str(row.uid):
                    # Only this provider's own reservation gives way; finalization refuses
                    # any other, and by then the rename has run.
                    if _meta_table_provisioning_status(holder) != "reserved" or not self._owns(holder):
                        raise ValueError(
                            f"Revision {later.revision} renames {old} to {new_name}, which "
                            f"MetaTable {holder.uid} already names. Drop or rename that table in "
                            "a release before the rename."
                        )
                    superseded.append(str(holder.uid))  # reserved, so nothing is attached yet
                claimed[model] = row
                if on_status is not None:
                    on_status(f"Revision {later.revision} renames {old} to {new_name}; "
                              f"MetaTable {row.uid} keeps its uid.")
        new = [qualified_name(*identities[model][1:]) for model, row in claimed.items() if row is None]
        renames = any(event.kind == "rename" for event in events)
        if renames or (new and unfollowed(events)):
            bound = {str(row.uid) for row in claimed.values() if row is not None}
            bound |= {str(self.alembic_registry.get_meta_table_uid()), *superseded}
            unknown = []
            for row in MetaTable.filter_by_body(
                timeout=timeout, data_source__uid__in=[data_source_uid],
                migration_provider_key=self.migration_provider_key, limit=5000,
            ):
                if str(row.uid) in bound or not self._owns(row):
                    continue
                later = fate(row)
                row_schema, row_name = row.relation
                declared = (_schema_key(row_schema), later.name) in model_by_name
                if not declared and later.lost is None and later.name not in (None, row_name):
                    # Finalization would delete it as a removed table while its rows live on
                    # under a name no model declares.
                    new_name = qualified_name(row_schema, later.name)
                    raise ValueError(
                        f"Revision {later.revision} renames {qualified_name(row_schema, row_name)} to "
                        f"{new_name}, but the provider {self.migration_provider_key} declares no "
                        f"model for {new_name}. Rename the model's table to {later.name}, or drop "
                        "the table with op.drop_table. Nothing was migrated."
                    )
                if new and later.lost is not None and not declared:
                    unknown.append((qualified_name(row_schema, row_name), later))
            if unknown:
                old = ", ".join(sorted(str(name) for name, _later in unknown))
                reasons = "; ".join(sorted({str(later.lost) for _name, later in unknown}))
                raise ValueError(
                    f"Cannot tell whether provider {self.migration_provider_key} renames {old} "
                    f"to {', '.join(sorted(new))}: {reasons}. A renamed table keeps its MetaTable "
                    "only when its revision renames it with op.rename_table or ALTER TABLE ... "
                    "RENAME TO; a table that is not renamed is dropped with op.drop_table before "
                    "that point. Nothing was migrated."
                )
        return claimed, superseded, self._check_time_index_columns(claimed, fate)

    def _refuse_unwritten_renames(
        self,
        existing: Mapping[type[Any], MetaTable | None],
        identities: Mapping[type[Any], tuple[str, str, str]],
        *,
        superseded: Sequence[str],
        data_source_uid: str,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> None:
        """Refuse a new table that looks like a renamed one, before any DDL (ADR 0041).

        After a table name changed in code without ``op.rename_table``, autogenerate writes a
        new, empty table, and the rows stay in the old one. The identifier, already in use,
        shows that. A model that writes none is compared with the provider's tables that no
        model declares any more: one that has more than half of its columns in the new table
        was probably renamed to it. A revision that renames it, or one that drops it and
        leaves the new table to another revision, says what became of it.
        """
        new = [model for model, row in existing.items()
               if row is None and _bound_meta_table_for_model(model) is None
               and resolve_metatable_identifier(model) is None]
        if not new:
            return
        from .history import schema_key as _schema_key

        declared = {(_schema_key(schema), name) for _source, schema, name in identities.values()}
        bound = {str(row.uid) for row in existing.values() if row is not None}
        bound |= {str(self.alembic_registry.get_meta_table_uid()), *superseded}
        orphans = [
            row for row in MetaTable.filter_by_body(
                timeout=timeout, data_source__uid__in=[data_source_uid],
                migration_provider_key=self.migration_provider_key, limit=5000)
            if str(row.uid) not in bound and self._owns(row)
            and _meta_table_provisioning_status(row) != "reserved"
            and (_schema_key(row.relation[0]), row.relation[1]) not in declared
        ]
        if not orphans:
            return
        from .renames import follow, former_names

        revisions = self.revisions()
        history = revisions.replay(revisions.applied(revisions.heads) or ())
        events = history.table_events
        for model in new:
            _source, schema, name = identities[model]
            written = set(former_names(events, schema, name))
            new_name = qualified_name(schema, name)
            columns = {str(column.name) for column in model.__table__.columns}
            for row in orphans:
                old_schema, old = row.relation
                held = {str(column["name"]) for column in row.table_contract.get("columns") or ()}
                same_schema = _schema_key(old_schema) == _schema_key(schema)
                if (same_schema and old in written) or 2 * len(held & columns) <= len(held):
                    continue
                later = follow(events, old_schema, old,
                               revisions.between(row.alembic_revision, revisions.heads))
                if (later.lost is None and later.name is None
                        and later.revision != history.created.get((_schema_key(schema), name))):
                    continue
                old_name = qualified_name(old_schema, old)
                in_schema = "" if _schema_key(schema) is None else f", schema={schema!r}"
                same_table = (
                    "If it is the same table, rename it in a revision written by hand "
                    f"(--no-autogenerate) with op.rename_table({old!r}, {name!r}{in_schema}): it "
                    "keeps its rows and its MetaTable. " if same_schema else
                    "A table cannot be renamed into another namespace, so if it is the same table, "
                    "copy its rows in a revision before one that drops it. ")
                raise ValueError(
                    f"{new_name} is new, no model of provider {self.migration_provider_key} declares "
                    f"{old_name} any more, and {new_name} has {len(held & columns)} of its {len(held)} "
                    f"columns, so {old_name} looks renamed. The migration would create an empty "
                    f"{new_name}, not move the rows of {old_name}. {same_table}If it is another table, "
                    f"drop {old_name} in one revision and create {new_name} in a later one, or keep "
                    "both by giving the new model an __metatable_identifier__. Nothing was migrated."
                )

    def _check_time_index_columns(self, claimed: Mapping[type[Any], MetaTable | None],
                                  fate: Callable[[MetaTable], Any] | None = None,
                                  ) -> dict[str, dict[str, list[str]]]:
        """Refuse, before any DDL, a time-index model whose time and index columns are not
        the table's once the pending revisions have run.

        A table's time and index columns change only when a revision renames them, as
        ``op.alter_column(..., new_column_name=...)`` does; finalization renames them in the
        table's profile (ADR 0039). A profile that was stale before this run is not refused
        but returned, for finalization to correct (MetaTables #197).
        """
        stale: dict[str, dict[str, list[str]]] = {}
        for model, row in claimed.items():
            profile = getattr(row, "time_indexed_profile", None)
            if (profile is None or not self._owns(row)
                    or not _is_platform_time_index_metatable_model(model)):
                continue
            declared = _declared_index_names(model)
            stored = [str(name) for name in profile.index_names or ()]
            later = fate(row) if fate is not None else None
            renames = later.columns if later is not None else {}
            expected = [renames.get(name, name) for name in stored]
            if declared == expected:
                continue
            former = {new: old for old, new in renames.items()}
            if profile_is_stale(row.table_contract, stored, [former.get(name, name) for name in declared]):
                # The table had the declared key before this run, whatever the pending
                # revisions do; finalization looks for it again in the table itself.
                stale[str(_meta_table_uid(row))] = {"from": expected, "to": declared}
                continue
            if later is not None and later.lost is not None:
                raise ValueError(
                    f"Cannot tell whether provider {self.migration_provider_key} renames the "
                    f"time-index columns {stored} of {qualified_name(*row.relation)} to {declared}: "
                    f"{later.lost}. Nothing was migrated."
                )
            model_name = getattr(model, "__qualname__", repr(model))
            raise ValueError(
                f"Model {model_name} declares the time-index columns {declared}, but "
                f"{qualified_name(*row.relation)} has {expected} once the pending revisions have "
                "run. A time-index table's time and index columns change only by renaming "
                "them in a revision with op.alter_column(table, old, new_column_name=new); "
                "a different grain is a new table. Nothing was migrated."
            )
        return stale

    def recognized_renames(
        self,
        prepared: PreparedAlembicMetaTableMigration,
        *,
        heads: Sequence[str],
        downgrade: bool = False,
        config: Any | None = None,
    ) -> tuple[dict[str, tuple[str, str]], dict[str, dict[str, str]]]:
        """The bound MetaTables whose tables, and whose columns, this run renamed.

        Returns uid -> (old name, new name) and uid -> {old column: new column}. An upgrade
        binds a renamed table's MetaTable to its model before Alembic runs; a downgrade
        that reverts a rename gives the MetaTable, or the column, its earlier name back.
        """
        from .renames import follow

        revisions = None
        events: dict[frozenset[str], list[Any]] = {}
        renamed: dict[str, tuple[str, str]] = {}
        columns: dict[str, dict[str, str]] = {}
        for model in dict.fromkeys(self.metatable_models):
            row = _bound_meta_table_for_model(model)
            uid = _meta_table_uid(row) if row is not None else None
            if uid in (None, "") or str(uid) not in prepared.meta_table_uids:
                continue
            schema, name = row.relation
            revisions = revisions or self.revisions(config)
            between = revisions.between(row.alembic_revision, heads, downgrade=downgrade)
            if not between:
                continue
            if between not in events:
                events[between] = revisions.events(between, downgrade=downgrade)
            later = follow(events[between], schema, name, between)
            if later.lost is not None or later.name is None:
                continue
            if later.name != name:
                # As the catalog and the database name them.
                renamed[str(uid)] = (str(row.physical_table_name), row._stored_name(str(later.name)))
            if later.columns:
                columns[str(uid)] = dict(later.columns)
        return renamed, columns

    def _resolve_provider_data_source_uid(self) -> str:
        # Unbound models resolve to the operation's source; an explicit binding
        # that differs from it is rejected below.
        data_source_uids: list[str] = []
        registry_uid = self.alembic_registry.get_data_source_uid()
        if registry_uid not in (None, ""):
            data_source_uids.append(str(registry_uid))
        for model in self.metatable_models:
            data_source_uids.append(_resolve_model_data_source_uid(model))

        unique_data_source_uids = list(dict.fromkeys(data_source_uids))
        if not unique_data_source_uids:
            raise ValueError(
                "AlembicMetaTableMigration requires a data source uid on the "
                "alembic registry or at least one provider MetaTable model."
            )
        if len(unique_data_source_uids) > 1:
            raise ValueError(
                "AlembicMetaTableMigration models must share one data source uid; got "
                f"{unique_data_source_uids!r}."
            )
        return unique_data_source_uids[0]

    def resolve_or_register_metatable_models(
        self,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        on_metatable_resolution: Callable[[type[Any], str, str, Any | None], Any] | None = None,
    ) -> list[Any]:
        """Reserve and bind provider-scoped models before Alembic runs."""

        prepared = self.prepare_for_alembic(timeout=timeout)
        reserved_by_relation = {item.relation: item for item in prepared.reserved_tables}
        if on_metatable_resolution is not None:
            for model in self.metatable_models:
                table_name = _migration_table_name(model)
                on_metatable_resolution(
                    model,
                    table_name,
                    "reserved",
                    reserved_by_relation.get(_physical_identity_from_model(model))
                    or _bound_meta_table_for_model(model),
                )
        return prepared.reserved_tables

    def resolve_or_register_metatable_model(
        self,
        model: type[Any],
        *,
        timeout: int | float | tuple[float, float] | None = None,
        on_metatable_resolution: Callable[[type[Any], str, str, Any | None], Any] | None = None,
    ) -> Any | None:
        if not _is_platform_managed_metatable_model(model):
            return None
        prepared = AlembicMetaTableMigration(
            package=self.package,
            migration_namespace=self.migration_namespace,
            script_location=self.script_location,
            target_metadata=self.target_metadata,
            alembic_registry=self.alembic_registry,
            metatable_models=[model],
        ).prepare_for_alembic(timeout=timeout)
        meta_table = prepared.reserved_tables[0] if prepared.reserved_tables else None
        if on_metatable_resolution is not None:
            on_metatable_resolution(
                model,
                _migration_table_name(model),
                "reserved",
                meta_table,
            )
        return meta_table


def load_alembic_metatable_migration_provider(
    provider: str | None = None,
    *,
    cwd: str | pathlib.Path | None = None,
) -> AlembicMetaTableMigration:
    """Load the selected Alembic MetaTable migration provider."""

    provider_refs = [provider] if provider else _conventional_provider_refs(cwd=cwd)
    last_error: Exception | None = None
    for provider_ref in provider_refs:
        if not provider_ref:
            continue
        try:
            loaded = _load_provider_reference(provider_ref, cwd=cwd)
        except (AttributeError, ImportError, ModuleNotFoundError) as exc:
            last_error = exc
            continue
        if not isinstance(loaded, AlembicMetaTableMigration):
            raise TypeError(
                f"Provider {provider_ref!r} must resolve to AlembicMetaTableMigration; "
                f"got {type(loaded).__name__}."
            )
        return loaded

    message = (
        "Could not find Alembic MetaTable migration provider. Define "
        "mainsequence_migrations.py:migration or pass --provider module.path:migration."
    )
    if last_error is not None:
        message = f"{message} Last error: {last_error}"
    raise RuntimeError(message)


def alembic_config_for_provider(
    migration: AlembicMetaTableMigration,
    *,
    sqlalchemy_url: str,
    owner_role_name: str | None = None,
    stdout: Any | None = None,
    output_buffer: Any | None = None,
) -> Any:
    try:
        from alembic.config import Config
    except ImportError as exc:
        raise RuntimeError("Alembic is required for MetaTable migrations.") from exc

    config = Config()
    if stdout is not None:
        config.stdout = stdout
    if output_buffer is not None:
        config.output_buffer = output_buffer
    config.set_main_option("script_location", migration.script_location)
    version_locations = _configure_alembic_version_locations(config, migration.version_locations)
    config.set_main_option("sqlalchemy.url", sqlalchemy_url.replace("%", "%%"))
    config.set_main_option("sqlalchemy.echo", "false")
    config.set_main_option("version_table", migration.version_table)
    if migration.version_table_schema:
        config.set_main_option("version_table_schema", migration.version_table_schema)
    if owner_role_name not in (None, ""):
        config.set_main_option("mainsequence.owner_role_name", str(owner_role_name))
        config.attributes["mainsequence_migration_owner_role_name"] = str(owner_role_name)
    config.attributes["mainsequence_migration_sqlalchemy_url"] = sqlalchemy_url
    config.attributes["mainsequence_migration_provider"] = migration
    config.attributes["target_metadata"] = migration.target_metadata
    config.attributes["alembic_version_table"] = migration.alembic_version_table
    config.attributes["version_table"] = migration.version_table
    config.attributes["version_table_schema"] = migration.version_table_schema
    config.attributes["version_locations"] = version_locations
    config.attributes["version_path"] = migration.resolved_version_path()
    return config


def apply_mainsequence_migration_role(connection: Any, config: Any) -> None:
    owner_role_name = None
    attributes = getattr(config, "attributes", None)
    if isinstance(attributes, Mapping):
        owner_role_name = attributes.get("mainsequence_migration_owner_role_name")
    if owner_role_name in (None, "") and hasattr(config, "get_main_option"):
        owner_role_name = config.get_main_option("mainsequence.owner_role_name")
    if owner_role_name in (None, ""):
        return

    try:
        from sqlalchemy import text
    except ImportError as exc:
        raise RuntimeError("SQLAlchemy is required to apply the migration owner role.") from exc

    escaped_role = str(owner_role_name).replace('"', '""')
    was_in_transaction = _connection_in_transaction(connection)
    connection.execute(text(f'SET ROLE "{escaped_role}"'))
    if not was_in_transaction and _connection_in_transaction(connection):
        commit = getattr(connection, "commit", None)
        if callable(commit):
            commit()


def _connection_in_transaction(connection: Any) -> bool:
    in_transaction = getattr(connection, "in_transaction", None)
    if not callable(in_transaction):
        return False
    try:
        return bool(in_transaction())
    except Exception:
        return False


def resolve_alembic_revision_metadata(
    *,
    script_location: str,
    revision: str,
    version_locations: str | Sequence[str] | None = None,
) -> tuple[str, str | None]:
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory
    except ImportError as exc:
        raise RuntimeError("Alembic is required to resolve migration revisions.") from exc

    config = Config()
    config.set_main_option("script_location", script_location)
    _configure_alembic_version_locations(config, version_locations)
    script = ScriptDirectory.from_config(config)
    resolved = script.get_revision(revision)
    if resolved is None:
        raise ValueError(f"Alembic revision {revision!r} was not found.")
    return str(resolved.revision), _normalize_down_revision(resolved.down_revision)


def _changed_authored_metadata(table: MetaTable | None, metadata: dict[str, Any],
                               renamed_columns: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Compare with the fresh reservation lookup, never a cached prior deployment.

    Omit equal or empty values so unchanged upgrades need no extra metadata/label
    reconciliation. Finalization still inspects physical shape and projections. A column
    this run renames is compared with what the catalog holds under its old name.
    """
    if table is None:
        return metadata
    changes = {}
    description = metadata.get("description")
    if description and description.strip() and description != table.description:
        changes["description"] = description
    labels = [" ".join(label.split()) for label in metadata.get("labels") or [] if label.strip()]
    if labels and set(labels) != set(table.labels):
        changes["labels"] = labels
    renamed_columns = renamed_columns or {}
    current = {}
    for column in table.table_contract.get("columns") or []:
        name = renamed_columns.get(column["name"], column["name"])
        if column["name"] not in renamed_columns.values() or column["name"] in renamed_columns:
            # A name a rename took over no longer holds what the catalog kept under it.
            current[name] = column
    columns = []
    for column in metadata.get("columns") or []:
        # Encryption is sent even when cleared, so the catalog can drop it (ADR 0025).
        fields = {key: value for key, value in column.items()
                  if key != "name" and (value or key == "encryption")
                  and (current.get(column["name"], {}).get(key) or None) != (value or None)}
        if fields:
            columns.append({"name": column["name"], **fields})
    if columns:
        changes["columns"] = columns
    # Unlike a description, a cadence the model no longer declares is sent, as null, to
    # clear the stored one (MetaTables #131).
    if "cadence" in metadata and metadata["cadence"] != getattr(table, "cadence", None):
        changes["cadence"] = metadata["cadence"]
    return changes


def _changed_concept(model: type[Any]) -> tuple[dict[str, Any], bool]:
    """What the model's concept name and example queries change in the catalog (ADR 0041).

    Also whether the API stores them. One that does not leaves both out of its tables and
    refuses a request that has them. Unlike a description, one the model no longer
    declares is sent, as null, to clear the stored one.
    """
    table = _bound_meta_table_for_model(model)
    declared = resolve_concept(model)
    stored = getattr(table, "model_fields_set", set())
    if not set(declared) <= set(stored):
        return {}, not any(declared.values())
    return {key: value or None for key, value in declared.items()
            if (value or None) != (getattr(table, key) or None)}, True


def _collection_create_row_from_registration_request(
    request: Any,
    *,
    migration_package: str,
    migration_namespace: str,
    migration_provider_key: str | None,
    alembic_version_meta_table_uid: str | None,
    alembic_revision: str | None,
) -> dict[str, Any]:
    data_source_uid = getattr(request, "data_source_uid", None)
    if data_source_uid in (None, ""):
        raise ValueError(
            "Alembic MetaTable collection-create requires the model registration "
            "request data_source_uid; data-source ownership is table-scoped, "
            "not a provider-request default."
        )
    physical_schema, physical_table_name = _request_contract_physical_identity(request)
    if physical_schema in (None, ""):
        raise ValueError("Alembic MetaTable collection-create requires physical_schema.")
    if physical_table_name in (None, ""):
        raise ValueError("Alembic MetaTable collection-create requires physical_table_name.")

    row: dict[str, Any] = {
        "data_source_uid": str(data_source_uid),
        "identifier": getattr(request, "identifier", None),
        "namespace": getattr(request, "namespace", None),
        "description": getattr(request, "description", None),
        "labels": list(getattr(request, "labels", None) or []),
        "management_mode": "platform_managed",
        "provisioning_status": "reserved",
        "is_alembic_managed": True,
        "migration_package": migration_package,
        "migration_namespace": migration_namespace,
        "migration_provider_key": migration_provider_key,
        "alembic_version_meta_table_uid": alembic_version_meta_table_uid,
        "alembic_revision": alembic_revision,
        "physical_schema": str(physical_schema),
        "physical_table_name": str(physical_table_name),
        "protect_from_deletion": bool(getattr(request, "protect_from_deletion", False)),
        "table_contract": _collection_create_table_contract_payload(
            request.table_contract
        ),
    }
    time_index_name = getattr(request, "time_index_name", None)
    if time_index_name not in (None, ""):
        row["time_index_name"] = str(time_index_name)
    cadence = getattr(request, "cadence", None)
    if cadence not in (None, ""):
        row["cadence"] = str(cadence)
    return row
def _validate_provider_runtime_data_source(
    *,
    data_source_uid: str,
) -> None:
    runtime_data_source = get_session_data_source()
    runtime_data_source_uid = getattr(runtime_data_source, "uid", None) or getattr(
        runtime_data_source,
        "data_source_uid",
        None,
    )
    if runtime_data_source_uid in (None, ""):
        raise RuntimeError("The resolved runtime DataSource does not expose a public UID.")
    if str(data_source_uid) == str(runtime_data_source_uid):
        return
    raise ValueError(
        "Alembic MetaTable provider DataSource does not match the effective API "
        f"routing context: provider={data_source_uid!r} "
        f"runtime={str(runtime_data_source_uid)!r}."
    )


def _validate_metatable_runtime_data_source(
    meta_table: MetaTable,
    *,
    data_source_uid: str,
) -> None:
    actual_data_source_uid = _meta_table_data_source_uid(meta_table)
    if actual_data_source_uid != str(data_source_uid):
        raise RuntimeError(
            "Backend returned a MetaTable outside the resolved runtime DataSource: "
            f"expected={str(data_source_uid)!r} "
            f"actual={actual_data_source_uid!r}."
        )


def _collection_create_table_contract_payload(table_contract: Any) -> dict[str, Any]:
    if isinstance(table_contract, MetaTableContract):
        payload = table_contract.model_dump(mode="json", by_alias=True, exclude_none=True)
    elif hasattr(table_contract, "model_dump"):
        payload = table_contract.model_dump(mode="json", by_alias=True, exclude_none=True)
    elif isinstance(table_contract, Mapping):
        payload = dict(table_contract)
    else:
        raise TypeError("Alembic MetaTable collection-create requires table_contract.")

    return payload


def _request_contract_physical_identity(request: Any) -> tuple[str | None, str | None]:
    table_contract = getattr(request, "table_contract", None)
    physical_schema = getattr(request, "physical_schema", None)
    if isinstance(table_contract, MetaTableContract):
        contract_schema = table_contract.physical.schema_
        return (
            str(physical_schema or contract_schema) if physical_schema or contract_schema else None,
            table_contract.physical.table_name,
        )
    if isinstance(table_contract, Mapping):
        physical = table_contract.get("physical")
        if isinstance(physical, Mapping):
            schema_value = (
                physical_schema
                or physical.get("schema")
                or physical.get("schema_")
                or physical.get("physical_schema")
            )
            table_value = physical.get("table_name")
            return (
                str(schema_value) if schema_value not in (None, "") else None,
                str(table_value) if table_value not in (None, "") else None,
            )
    return (
        str(physical_schema) if physical_schema not in (None, "") else None,
        None,
    )


def _bound_meta_table_for_model(model: type[Any]) -> MetaTable | None:
    return model.get_meta_table()


def _conventional_provider_refs(*, cwd: str | pathlib.Path | None = None) -> list[str]:
    refs = [DEFAULT_ALEMBIC_PROVIDER_REFERENCE]
    package_name = _code_repository_package_name(cwd=cwd)
    if package_name:
        refs.append(f"{package_name}.migrations:migration")
    return refs


def _load_provider_reference(
    provider_ref: str,
    *,
    cwd: str | pathlib.Path | None = None,
) -> Any:
    module_name, attr_name = _parse_provider_reference(provider_ref)
    cwd_path = pathlib.Path(cwd or pathlib.Path.cwd()).resolve()
    added_path = False
    if str(cwd_path) not in sys.path:
        sys.path.insert(0, str(cwd_path))
        added_path = True
    try:
        module = importlib.import_module(module_name)
        return getattr(module, attr_name)
    finally:
        if added_path:
            try:
                sys.path.remove(str(cwd_path))
            except ValueError:
                pass


def _parse_provider_reference(provider_ref: str) -> tuple[str, str]:
    if ":" not in provider_ref:
        raise ValueError("Provider must have shape module.path:migration.")
    module_name, attr_name = provider_ref.split(":", 1)
    if not module_name or not attr_name:
        raise ValueError("Provider must have shape module.path:migration.")
    return module_name, attr_name


def _code_repository_package_name(*, cwd: str | pathlib.Path | None = None) -> str | None:
    pyproject_path = pathlib.Path(cwd or pathlib.Path.cwd()).resolve() / "pyproject.toml"
    if not pyproject_path.exists():
        return None
    import tomllib

    try:
        pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    code_repository_name = pyproject.get("project", {}).get("name")
    if not code_repository_name:
        return None
    package_name = str(code_repository_name).replace("-", "_")
    package_name = "".join(ch for ch in package_name if ch.isalnum() or ch == "_")
    return package_name or None


def _metadata_tables(target_metadata: Any) -> list[Any]:
    tables = getattr(target_metadata, "tables", None)
    return [] if tables is None else list(tables.values())


def _normalize_provider_default_schemas(models: Sequence[type[Any]]) -> None:
    for model in models:
        if _is_platform_managed_metatable_model(model):
            _normalize_table_default_schema(_resolve_table(model))


def _ensure_provider_time_index_grain_indexes(models: Sequence[type[Any]]) -> None:
    for model in models:
        if not _is_platform_time_index_metatable_model(model):
            continue
        table = _resolve_table(model)
        time_index_name = _resolve_time_index_name(model)
        index_names = _resolve_time_index_names(model, time_index_name=time_index_name)
        _validate_time_index_contract(
            columns=list(table.columns),
            time_index_name=time_index_name,
            index_names=index_names,
        )
        _ensure_time_index_unique_grain_index(table=table, index_names=index_names)


def _normalize_down_revision(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, Sequence):
        return ",".join(str(item) for item in value)
    return str(value)


def _migration_table_name(model: type[Any]) -> str:
    """Return the authored SQLAlchemy table name used for migration preparation."""

    table_name = _table_name(_resolve_table(model))
    if table_name in (None, ""):
        model_name = getattr(model, "__qualname__", repr(model))
        raise ValueError(
            f"Alembic MetaTable migrations require a SQLAlchemy table name for {model_name}."
        )
    return str(table_name)


def _migration_physical_identity(
    model: type[Any],
    *,
    data_source_uid: str,
) -> tuple[str, str, str]:
    schema, table_name = _physical_identity_from_model(model)
    return str(data_source_uid), schema, table_name


def _format_physical_identity(identity: tuple[str, str, str]) -> str:
    data_source_uid, schema, table_name = identity
    return (
        f"data_source_uid={data_source_uid} "
        f"physical_schema={schema} "
        f"physical_table_name={table_name}"
    )


def _get_metatables_by_model_physical_identity(
    models: Sequence[type[Any]],
    *,
    data_source_uid: str,
    timeout: int | float | tuple[float, float] | None = None,
) -> dict[tuple[str, str, str], MetaTable]:
    identities_by_resource: dict[type[MetaTable], list[tuple[str, str, str]]] = {}
    for model in models:
        identities_by_resource.setdefault(
            _metatable_resource_class_for_model(model),
            [],
        ).append(_migration_physical_identity(model, data_source_uid=data_source_uid))

    resolved: dict[tuple[str, str, str], Any] = {}
    for meta_table_cls, identities in identities_by_resource.items():
        matches = _get_metatables_by_physical_identity(
            identities,
            timeout=timeout,
            meta_table_cls=meta_table_cls,
        )
        duplicate_identities = set(resolved).intersection(matches)
        if duplicate_identities:
            duplicate_list = "; ".join(
                _format_physical_identity(identity) for identity in sorted(duplicate_identities)
            )
            raise ValueError(
                "MetaTable physical identities are not unique across provider models: "
                f"{duplicate_list}."
            )
        resolved.update(matches)
    return resolved


def _get_metatables_by_physical_identity(
    identities: Sequence[tuple[str, str, str]],
    *,
    timeout: int | float | tuple[float, float] | None = None,
    meta_table_cls: type[MetaTable] = MetaTable,
) -> dict[tuple[str, str, str], MetaTable]:
    unique_identities = list(dict.fromkeys(identities))
    if not unique_identities:
        return {}

    data_source_uids = list(dict.fromkeys(identity[0] for identity in unique_identities))
    names = relation_filters(identity[1:] for identity in unique_identities)
    matches = meta_table_cls.filter_by_body(
        timeout=timeout,
        data_source__uid__in=data_source_uids,
        **names,
        # Every name in every schema, up to what the API returns at once.
        limit=min(len(data_source_uids) * len(names["physical_schema__in"])
                  * len(names["physical_table_name__in"]), 5000),
    )
    if not matches:
        return {}

    target_identities = set(unique_identities)
    # An external table without a namespace can hold the name SQLite gives a namespace's table.
    stored_on_sqlite = {(source, sqlite_table_name(schema, name)): (source, schema, name)
                        for source, schema, name in unique_identities}
    matched_by_identity: dict[tuple[str, str, str], MetaTable] = {}
    for meta_table in matches:
        identity = _meta_table_full_physical_identity(meta_table)
        if identity is None:
            raise ValueError(
                f"Backend returned a {meta_table_cls.__name__} row without complete "
                "physical identity while resolving migration provider models."
            )
        if meta_table._is_on_sqlite:
            identity = stored_on_sqlite.get((identity[0], str(meta_table.physical_table_name)), identity)
        if identity not in target_identities:
            continue
        if identity in matched_by_identity:
            raise ValueError(
                "MetaTable physical identity "
                f"{_format_physical_identity(identity)} is not unique; found multiple "
                "catalog rows."
            )
        matched_by_identity[identity] = meta_table
    return matched_by_identity


def _find_existing_alembic_registry(
    request: MetaTableRegistrationRequest,
    *,
    migration_package: str,
    migration_namespace: str,
    migration_provider_key: str,
    timeout: int | float | tuple[float, float] | None = None,
) -> MetaTable | None:
    physical_schema, physical_table_name = _request_contract_physical_identity(request)
    if physical_schema in (None, "") or physical_table_name in (None, ""):
        raise ValueError(
            "Alembic registry resolution requires physical schema and table name."
        )
    identity = (
        str(request.data_source_uid),
        str(physical_schema),
        str(physical_table_name),
    )
    matches = _get_metatables_by_physical_identity(
        [identity],
        timeout=timeout,
        meta_table_cls=MetaTable,
    )
    meta_table = matches.get(identity)
    if meta_table is None:
        return None
    _validate_alembic_registry_catalog_state(
        meta_table,
        request=request,
        migration_package=migration_package,
        migration_namespace=migration_namespace,
        migration_provider_key=migration_provider_key,
    )
    _validate_metatable_runtime_data_source(
        meta_table,
        data_source_uid=request.data_source_uid,
    )
    return meta_table


def _meta_table_data_source_uid(meta_table: MetaTable) -> str | None:
    data_source_uid = getattr(meta_table, "data_source_uid", None)
    if data_source_uid not in (None, ""):
        return str(data_source_uid)
    data_source = getattr(meta_table, "data_source", None)
    if isinstance(data_source, Mapping):
        uid = data_source.get("uid") or data_source.get("data_source_uid")
    else:
        uid = getattr(data_source, "uid", None) or getattr(data_source, "data_source_uid", None)
    if uid in (None, ""):
        return None
    return str(uid)


def _meta_table_full_physical_identity(
    meta_table: MetaTable,
) -> tuple[str, str, str] | None:
    data_source_uid = _meta_table_data_source_uid(meta_table)
    identity = _physical_identity_from_metatable(meta_table)
    if data_source_uid in (None, "") or identity is None:
        return None
    schema, table_name = identity
    return data_source_uid, schema, table_name


def _validate_alembic_registry_catalog_state(
    meta_table: MetaTable,
    *,
    request: MetaTableRegistrationRequest,
    migration_package: str,
    migration_namespace: str,
    migration_provider_key: str | None,
) -> None:
    errors: list[str] = []
    management_mode = getattr(meta_table, "management_mode", None)
    if management_mode != "platform_managed":
        errors.append(f"management_mode={management_mode!r}, expected 'platform_managed'")

    schema_management_mode = getattr(meta_table, "schema_management_mode", None)
    if schema_management_mode != "alembic_managed":
        errors.append(
            f"schema_management_mode={schema_management_mode!r}, expected 'alembic_managed'"
        )

    provisioning_status = getattr(meta_table, "provisioning_status", None)
    if provisioning_status not in {"reserved", "active"}:
        errors.append(
            f"provisioning_status={provisioning_status!r}, expected 'reserved' or 'active'"
        )

    parent_registry_uid = getattr(meta_table, "alembic_version_meta_table_uid", None)
    if parent_registry_uid not in (None, ""):
        errors.append(
            "alembic_version_meta_table_uid must be empty because the provider registry "
            "is the migration root"
        )

    expected_provider_fields = {
        "migration_package": migration_package,
        "migration_namespace": migration_namespace,
        "migration_provider_key": migration_provider_key,
    }
    for field_name, expected in expected_provider_fields.items():
        actual = getattr(meta_table, field_name, None)
        if actual != expected:
            errors.append(f"{field_name}={actual!r}, expected {expected!r}")

    expected_physical_schema, expected_physical_table_name = (
        _request_contract_physical_identity(request)
    )
    actual_physical_schema, actual_physical_table_name = meta_table.relation
    for field_name, actual, expected in (
        ("identifier", meta_table.identifier, request.identifier),
        ("namespace", meta_table.namespace, request.namespace),
        ("physical_schema", actual_physical_schema, expected_physical_schema),
        ("physical_table_name", actual_physical_table_name, expected_physical_table_name),
    ):
        if actual != expected:
            errors.append(f"{field_name}={actual!r}, expected {expected!r}")

    if errors:
        identifier = getattr(meta_table, "identifier", None) or _meta_table_uid(meta_table)
        raise RuntimeError(
            "Alembic registry reservation returned an incompatible catalog row "
            f"{identifier!r}: "
            + "; ".join(errors)
            + ". The registry must be a platform-managed, Alembic-managed root. "
            "Do not reuse an external_registered Alembic registry."
        )


def _meta_table_provisioning_status(meta_table: MetaTable) -> str | None:
    provisioning_status = meta_table.provisioning_status
    if provisioning_status in (None, ""):
        return None
    return str(provisioning_status)


def _meta_table_uid(meta_table: MetaTable) -> str | None:
    uid = meta_table.uid
    if uid in (None, ""):
        return None
    return str(uid)


def _finalize_in_batches(
    meta_table_uids: Sequence[str],
    finalize: Callable[[list[str]], ManagedMetaTableFinalizeResponse],
    *,
    on_status: Callable[[str], Any] | None = None,
) -> ManagedMetaTableFinalizeResponse:
    """Finalize ``FINALIZE_BATCH_SIZE`` tables per request and merge the results.

    Every batch is sent even when an earlier one reports failed tables, so the merged
    response lists them all. A batch that raises stops the run; the batches before it
    stay finalized, and a rerun finalizes the rest.
    """
    uids = list(meta_table_uids)
    responses = []
    for start in range(0, len(uids), FINALIZE_BATCH_SIZE):
        batch = uids[start:start + FINALIZE_BATCH_SIZE]
        if on_status is not None and len(uids) > FINALIZE_BATCH_SIZE:
            on_status(f"Finalizing MetaTables {start + 1}-{start + len(batch)} of {len(uids)}.")
        responses.append(finalize(batch))
    if len(responses) == 1:
        return responses[0]
    counts = ("finalized_count", "active_count", "reserved_count", "failed_count", "deleted_count")
    return ManagedMetaTableFinalizeResponse(
        ok=all(response.ok for response in responses),
        tables=[item for response in responses for item in response.tables],
        **{
            name: sum(getattr(response, name, 0) or 0 for response in responses)
            for name in counts
        },
    )


def _finalize_result_physical_identity(
    item: ManagedMetaTableFinalizeTableResult,
) -> tuple[str, str] | None:
    table_name = item.physical_table_name
    if table_name in (None, ""):
        return None
    schema = item.physical_schema
    if schema in (None, ""):
        return None
    return str(schema), str(table_name)


def _finalize_table_failed(item: ManagedMetaTableFinalizeTableResult) -> bool:
    return not item.deleted and (
        item.provisioning_status != "active"
        or item.physical_table_exists is False
        or item.error not in (None, "", {})
    )


def _finalize_failure_message(item: ManagedMetaTableFinalizeTableResult) -> str:
    identifier = item.identifier or item.meta_table_uid or "<unknown>"
    physical_schema = item.physical_schema or "no-physical-schema"
    physical_table_name = item.physical_table_name or "no-physical-table"
    parts = [
        "Finalize-managed table failed",
        f"identifier={identifier}",
        f"physical_schema={physical_schema}",
        f"physical_table_name={physical_table_name}",
        f"provisioning_status={item.provisioning_status}",
        f"physical_table_exists={item.physical_table_exists}",
        f"finalized={item.finalized}",
    ]
    if item.error not in (None, "", {}):
        parts.append(f"error={json.dumps(item.error, sort_keys=True, default=str)}")
    return " ".join(parts)


def _metatable_resource_class_for_model(model: type[Any]) -> type[MetaTable]:
    if _is_platform_time_index_metatable_model(model):
        return TimeIndexMetaTable
    return MetaTable


def _bind_model_to_existing_metatable(model: Any, meta_table: MetaTable) -> None:
    bind = getattr(model, "_bind_meta_table", None)
    if not callable(bind):
        model_name = getattr(model, "__qualname__", repr(model))
        raise TypeError(
            f"Migration MetaTable model {model_name} cannot bind an existing MetaTable row."
        )
    bind(meta_table)


def _metatable_from_finalize_result(
    model: type[Any],
    item: ManagedMetaTableFinalizeTableResult,
) -> MetaTable:
    resource_cls = _metatable_resource_class_for_model(model)
    return resource_cls.model_construct(
        uid=item.meta_table_uid,
        data_source_uid=_resolve_model_data_source_uid(model),
        identifier=item.identifier,
        management_mode="platform_managed",
        provisioning_status=item.provisioning_status,
        schema_management={},
        schema_management_mode=item.schema_management_mode or "backend_managed",
        migration_provider_key=item.migration_provider_key,
        alembic_version_meta_table_uid=item.alembic_version_meta_table_uid,
        physical_schema=item.physical_schema,
        physical_table_name=item.physical_table_name,
        table_kind=item.table_kind,
        time_indexed=item.time_indexed,
        **({"cadence": item.cadence} if resource_cls is TimeIndexMetaTable else {}),
    )


def _is_platform_managed_metatable_model(model: Any) -> bool:
    return isinstance(model, type) and issubclass(model, PlatformManagedMetaTable)


def _is_platform_time_index_metatable_model(model: Any) -> bool:
    return isinstance(model, type) and issubclass(model, PlatformTimeIndexMetaTable)


def _declared_index_names(model: type[Any]) -> list[str]:
    """The time and index columns a time-index model declares, time column first."""
    time_index_name = _resolve_time_index_name(model)
    return [str(name) for name in
            _resolve_time_index_names(model, time_index_name=time_index_name)]


__all__ = [
    "AlembicMetaTableCatalogRefreshContext",
    "AlembicMetaTableMigration",
    "AlembicProviderPhysicalStateError",
    "BranchAccessConflict",
    "BranchAccessRefused",
    "AlembicVersionMetaTable",
    "DEFAULT_ALEMBIC_PROVIDER_REFERENCE",
    "DEFAULT_ALEMBIC_VERSION_COLUMN_NAME",
    "DEFAULT_ALEMBIC_VERSION_IDENTIFIER",
    "DEFAULT_ALEMBIC_VERSION_NAMESPACE",
    "DEFAULT_ALEMBIC_VERSION_TABLE_NAME",
    "PreparedAlembicMetaTableMigration",
    "alembic_config_for_provider",
    "apply_mainsequence_migration_role",
    "build_alembic_version_metatable",
    "build_metatable_migration_provider",
    "build_metatable_model_registry",
    "load_alembic_metatable_migration_provider",
    "metadata_for_models",
    "namespace_version_location",
    "namespace_version_slug",
    "resolve_alembic_revision_metadata",
    "run_mainsequence_alembic_env",
    "MigrationScaffoldFile",
    "MigrationScaffoldResult",
    "scaffold_migration_package",
]
