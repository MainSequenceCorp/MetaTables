"""Finalize reserved Alembic-managed MetaTables from current physical shape."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from contextlib import nullcontext
from time import perf_counter
from typing import Annotated, Any, NamedTuple
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.backend.backends.access import check_table_security_on_commit
from metatables.api.backend.backends.operations import (
    PhysicalConnectionUnavailable,
    PhysicalIntrospectionError,
    caller_table_source,
    introspect_physical_tables,
    rebuild_index_statistics,
)
from metatables.api.backend.backends.timescale import (
    TimescaleError,
    convert_time_index_table,
    ensure_hypertable,
)
from metatables.api.backend.contracts.storage_layouts import StorageLayoutValidationError
from metatables.api.backend.contracts.table_contracts import ContractValidationError
from metatables.api.backend.domain.catalog_rules import CatalogAccessError, CatalogInvariantError
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.domain.label_rules import LabelInvariantError, normalize_label_name
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import DataSourceProvider
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.operations.finalize_managed import (
    contract_from_physical_snapshot,
    corrected_time_index_profile,
    foreign_key_target_names,
    rename_storage_layout,
    renamed_keys,
)
from metatables.api.backend.operations.register_catalog import time_index_spec_from_contract
from metatables.api.backend.operations.table_namespaces import (
    LastNamespaceError,
    reconcile_declared_namespaces,
)
from metatables.api.backend.persistence import table_events
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.labels import LabelRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import (
    DataSource,
    MetaTable,
    MetaTableColumn,
    MetaTableForeignKey,
    MetaTableIndex,
    TimeIndexTable,
)
from metatables.api.backend.persistence.projections import (
    contract_projection_matches,
    load_contract_projections,
    materialize_contract_projection,
    resolved_foreign_key_targets,
    same_contract_state,
)
from metatables.api.backend.persistence.table_queries import TableQueryRepository
from metatables.contracts.time_index_profile import profile_is_stale

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])

# Inspections of one request before a table that changes during each of them fails.
INSPECTION_ATTEMPTS = 3
# Authored metadata the catalog keeps beside the table contract.
NOT_IN_CONTRACT = {"namespaces", "concept_name", "example_queries"}


class AuthoredColumnMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None = None
    label: str | None = None
    logical_name: str | None = None
    # Present (even as null) when the client's model says whether the column is encrypted.
    encryption: dict[str, Any] | None = None


class ExampleQuery(BaseModel):
    """An example the author wrote for Auto Ontology, sent there unchanged (ADR 0041)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=500)
    description: str = Field(min_length=1)
    sql: str = Field(min_length=1)


class AuthoredTableMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    labels: list[str] = Field(default_factory=list)
    columns: list[AuthoredColumnMetadata] = Field(default_factory=list)
    # The namespaces the application's code declares for the table (ADR 0028). Present
    # only when they differ from the table's declared ones; absent changes nothing.
    namespaces: list[str] | None = Field(default=None, max_length=50)
    # The cadence a time-index model declares, null when it declares none. Present only
    # when it differs; absent changes nothing (MetaTables #131).
    cadence: str | None = Field(
        default=None, max_length=32, pattern=r"^[1-9][0-9]*(mo|s|m|h|d|w|q|y)$"
    )
    # The concept the table holds data about, and example queries for it (ADR 0041).
    # Present only when they differ, null when the model declares none any more.
    concept_name: str | None = Field(default=None, min_length=1, max_length=255)
    example_queries: list[ExampleQuery] | None = Field(default=None, max_length=100)

    @field_validator("labels")
    @classmethod
    def valid_labels(cls, labels):
        return [normalize_label_name(label) for label in labels if label.strip()]


class PhysicalRename(BaseModel):
    """A table a revision of this run renamed, in its schema (ADR 0037)."""

    model_config = ConfigDict(extra="forbid")

    from_table_name: str = Field(min_length=1, max_length=255)
    table_name: str = Field(min_length=1, max_length=255)


class DeclaredTimeIndex(BaseModel):
    """The time-index profile a model declares, to correct a stale one (ADR 0039)."""

    model_config = ConfigDict(extra="forbid")

    time_index_name: str = Field(min_length=1, max_length=63)
    index_names: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        min_length=1, max_length=64)
    storage_layout: dict[str, Any] | None = None


class FinalizeManagedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meta_table_uids: list[UUID] = Field(min_length=1, max_length=200)
    migration_package: str | None = Field(default=None, max_length=128)
    migration_namespace: str | None = Field(default=None, max_length=255)
    migration_provider_key: str | None = Field(default=None, max_length=384)
    alembic_version_meta_table_uid: UUID | None = None
    alembic_revision: str | None = Field(default=None, max_length=255)
    # Tables the client removed from its models or dropped in this run. Only
    # these may lose their binding when absent; absence alone is never removal.
    removed_meta_table_uids: list[UUID] = Field(default_factory=list, max_length=200)
    # Tables this run's revisions renamed. Each keeps its MetaTable, bound to the new
    # name once the new table exists and the old one does not.
    renamed_meta_tables: dict[UUID, PhysicalRename] = Field(default_factory=dict, max_length=200)
    # Columns this run's revisions renamed, old name -> new name. The time-index profile
    # and what the catalog holds about each column follow the rename (ADR 0039).
    renamed_columns: dict[UUID, dict[str, str]] = Field(default_factory=dict, max_length=200)
    # What the models declare where the stored time-index profile is stale. It corrects the
    # profile only when the table is keyed by it and no longer by the stored one (#197).
    time_index_profiles: dict[UUID, DeclaredTimeIndex] = Field(default_factory=dict, max_length=200)

    @field_validator("renamed_columns")
    @classmethod
    def valid_column_renames(cls, renamed_columns):
        for renames in renamed_columns.values():
            names = [*renames, *renames.values()]
            if len(renames) > 1600 or any(not name or len(name) > 128 for name in names) or (
                    len(set(renames.values())) != len(renames)):
                raise ValueError("Each column is renamed once, to a distinct name of 1 to 128 characters.")
        return renamed_columns
    code_repository_context: dict[str, Any] | None = None
    authored_metadata: dict[UUID, AuthoredTableMetadata] | None = None


def _renamed_column_stats(stats: Any, renames: dict[str, str]) -> Any:
    """Index statistics whose per-column bounds are kept under the columns' new names."""
    if not isinstance(stats, dict) or not isinstance(stats.get("multi_index_column_stats"), dict):
        return stats
    return {**stats, "multi_index_column_stats": renamed_keys(stats["multi_index_column_stats"], renames)}


def _rebuild_statistics(session: Session, sources: DataSourceProvider, source_uid: UUID,
                        actor: TrustedActorFacts, uid: UUID) -> None:
    """Store the statistics of a table whose profile was corrected, read from its rows.

    The correction has committed without any, so an updater never resumes from progress
    kept for the old columns. A rebuild that fails leaves them empty, as for a table no
    chunk was written to, and the next chunk insert builds them.
    """
    try:
        source = caller_table_source(sources.get(source_uid), session, actor, table_uid=uid, finalize=True)
        table, specialization = session.get(MetaTable, uid), session.get(TimeIndexTable, uid)
        names = tuple(specialization.index_names)
        stats = rebuild_index_statistics(
            source=source,
            physical_schema=table.physical_schema,
            physical_table_name=table.physical_table_name,
            time_index_name=specialization.time_index_name,
            identity_dimensions=names[1:],
            column_types=TableQueryRepository(session).column_types(table_uid=uid, names=names),
        )
        specialization.index_stats = stats if stats["_GLOBAL_"]["max"] is not None else {}
        session.commit()
    except Exception:
        session.rollback()
        logger.warning("Time-index statistics were not rebuilt after a profile correction", exc_info=True)


def physical_hypertable_converter() -> Callable[..., None]:
    return ensure_hypertable


def physical_finalization_introspector() -> Callable[..., dict]:
    return introspect_physical_tables


def _missing_error(root: bool, other_schemas: list[str]) -> dict:
    error = {
        "code": "physical_table_missing",
        "detail": "Alembic version table is missing." if root else (
            "Physical table is missing and the request did not name it as removed."
        ),
    }
    if other_schemas:
        error["other_schemas"] = other_schemas
    return error


def _row(table: MetaTable | None, uid: UUID, *, previous: str = "unknown", exists: bool = False,
         finalized: bool = False, deleted: bool = False, error: dict | None = None,
         specialization: TimeIndexTable | None = None) -> dict:
    return {
        "meta_table_uid": str(uid),
        "identifier": table.identifier if table else None,
        "physical_schema": table.physical_schema if table else None,
        "physical_table_name": table.physical_table_name if table else None,
        "previous_provisioning_status": previous,
        "provisioning_status": "deleted" if deleted else table.provisioning_status if table else "unknown",
        "table_kind": "time_indexed" if specialization else "relational" if table else "unknown",
        "time_indexed": specialization is not None,
        "cadence": specialization.cadence if specialization else None,
        "finalized": finalized,
        "physical_table_exists": exists,
        "deleted": deleted,
        "schema_management_mode": table.schema_management_mode if table else None,
        "migration_package": table.migration_package if table else None,
        "migration_namespace": table.migration_namespace if table else None,
        "migration_provider_key": table.migration_provider_key if table else None,
        "alembic_version_meta_table_uid": (
            str(table.alembic_version_meta_table_uid) if table and table.alembic_version_meta_table_uid else None
        ),
        "alembic_revision": table.alembic_revision if table else None,
        "error": error,
    }


class _Binding(NamedTuple):
    """What the catalog says about a table that its inspection relies on, as plain values.

    The revision and the stored snapshot change when another request finalizes or
    inspects the table, whose facts may then be newer than this request's.
    """

    source: tuple  # the DataSource's UID, then its settings when the catalog has its row
    physical_schema: str | None
    physical_table_name: str
    renamed_to: str | None
    provisioning_status: str
    alembic_revision: str | None
    introspection_snapshot: dict | None


class _Admission(NamedTuple):
    """The requested tables the actor may finalize, and a result row for each refused one."""

    rows: list
    eligible: list  # (uid, table, previous status, time-index profile)
    renaming: dict
    source_uid: UUID | None
    bindings: dict


def _admit(session: Session, payload: FinalizeManagedRequest, actor: TrustedActorFacts,
           requested: list[UUID], guards: dict, *, lock: bool) -> _Admission:
    """Authorize the batch and check it against the catalog, writing nothing.

    It runs before the inspection, and again with ``lock`` under the catalog lock,
    which decides (MetaTables #206).
    """
    renames = payload.renamed_meta_tables
    version_root = payload.alembic_version_meta_table_uid
    root_table = session.get(MetaTable, version_root) if version_root is not None else None
    if version_root is not None and (root_table is None or root_table.management_mode != 'platform_managed' or root_table.schema_management_mode != 'alembic_managed' or (root_table.alembic_version_meta_table_uid is not None) or any((value is not None and getattr(root_table, field) != value for field, value in guards.items())) or (not GrantRepository(session).may_access_table(table_uid=version_root, actor=actor, action="tables.migrate"))):
        raise HTTPException(status_code=404, detail="Alembic version MetaTable was not found.")
    rows = []
    eligible = []
    source_uid = None
    # One query each for the whole batch, never one per table: an unchanged
    # provider pays a round trip per statement (MetaTables #63).
    query = select(MetaTable).where(MetaTable.uid.in_(requested)).order_by(MetaTable.uid)
    tables = {table.uid: table for table in session.scalars(query.with_for_update() if lock else query)}
    migratable = set(session.scalars(select(MetaTable.uid).where(
        MetaTable.uid.in_(list(tables)), GrantRepository.table_access_predicate(actor, "tables.migrate"))))
    specializations = {row.meta_table_uid: row for row in session.scalars(
        select(TimeIndexTable).where(TimeIndexTable.meta_table_uid.in_(list(tables))))}
    for uid in requested:
        table = tables.get(uid)
        if table is None or uid not in migratable:
            rows.append(_row(None, uid, error={"code": "meta_table_not_found", "detail": "MetaTable was not found."}))
            continue
        previous = table.provisioning_status
        specialization = specializations.get(uid)
        if source_uid is None:
            source_uid = table.data_source_uid
        if source_uid != table.data_source_uid or (
            root_table is not None and root_table.data_source_uid != table.data_source_uid
        ):
            rows.append(_row(table, uid, previous=previous, specialization=specialization,
                             error={"code": "mixed_data_sources", "detail": "All finalized MetaTables must use one data source."}))
            continue
        if table.management_mode != "platform_managed" or table.schema_management_mode != "alembic_managed":
            rows.append(_row(table, uid, previous=previous, specialization=specialization,
                             error={"code": "not_alembic_managed", "detail": "Only Alembic-managed MetaTables may be finalized."}))
            continue
        if any(value is not None and getattr(table, field) != value for field, value in guards.items()):
            rows.append(_row(table, uid, previous=previous, specialization=specialization,
                             error={"code": "provider_mismatch", "detail": "MetaTable belongs to another Alembic provider."}))
            continue
        eligible.append((uid, table, previous, specialization))
    # A rename is checked against the catalog before the database: the row still has
    # the old name, and no other MetaTable has the new one (ADR 0037).
    renaming = {}
    for uid, table, previous, specialization in list(eligible):
        rename = renames.get(uid)
        if rename is None or table.physical_table_name == rename.table_name:
            continue  # nothing to rename, or a retry after the rename was recorded
        error = None
        holder = None if table.physical_table_name != rename.from_table_name else session.scalar(
            select(MetaTable).where(
                MetaTable.data_source_uid == table.data_source_uid,
                MetaTable.physical_schema == table.physical_schema,
                MetaTable.physical_table_name == rename.table_name,
                MetaTable.uid != uid).limit(1))
        if table.physical_table_name != rename.from_table_name:
            error = {"code": "rename_mismatch", "detail": (
                f"The MetaTable names {table.physical_table_name}, not {rename.from_table_name}.")}
        elif holder is not None and not (
                # A reservation of the new name, as authoring against a database makes, was
                # never finalized and has nothing attached: the rename supersedes it.
                holder.provisioning_status == "reserved"
                and holder.alembic_version_meta_table_uid == table.alembic_version_meta_table_uid
                and holder.uid not in tables
                and GrantRepository(session).may_access_table(
                    table_uid=holder.uid, actor=actor, action="tables.migrate")):
            error = {"code": "rename_target_registered", "detail": (
                f"Another MetaTable already names {rename.table_name}.")}
        if error is not None:
            eligible.remove((uid, table, previous, specialization))
            rows.append(_row(table, uid, previous=previous, specialization=specialization, error=error))
        else:
            renaming[uid] = rename
    settings = None
    if eligible:
        settings = session.execute(select(
            DataSource.class_type, DataSource.configuration, DataSource.storage_access_mode, DataSource.status,
        ).where(DataSource.uid == source_uid)).one_or_none()
    return _Admission(
        rows=rows, eligible=eligible, renaming=renaming, source_uid=source_uid,
        bindings={uid: _Binding(
            source=(source_uid, *(settings or ())),
            physical_schema=table.physical_schema,
            physical_table_name=table.physical_table_name,
            renamed_to=renaming[uid].table_name if uid in renaming else None,
            provisioning_status=table.provisioning_status,
            alembic_revision=table.alembic_revision,
            introspection_snapshot=table.introspection_snapshot,
        ) for uid, table, _, _ in eligible},
    )


def _inspect(session: Session, sources: DataSourceProvider, physical_introspect: Callable[..., dict],
             source_uid: UUID, bindings: dict[UUID, _Binding]) -> tuple[Any, dict]:
    """The DataSource and what its database holds for each binding, and for each new name.

    The catalog transaction ends first: a slow inspection keeps no catalog connection.
    """
    started = perf_counter()
    try:
        source = sources.get(source_uid)
        session.rollback()
        return source, physical_introspect(
            source=source,
            physical_tables=[(binding.physical_schema, binding.physical_table_name)
                             for binding in bindings.values()] + [
                (binding.physical_schema, binding.renamed_to)
                for binding in bindings.values() if binding.renamed_to is not None],
        )
    except DataSourceAdmissionError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        session.rollback()
        raise HTTPException(status_code=503, detail="DataSource is unavailable.") from exc
    finally:
        logger.info("Managed finalization: physical inspection of %s tables took %.3fs",
                    len(bindings), perf_counter() - started)


@router.post("/finalize-managed/")
def finalize_managed(
    payload: FinalizeManagedRequest,
    response: Response,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    physical_introspect: Callable[..., dict] = Depends(physical_finalization_introspector),
    make_hypertable: Callable[..., None] = Depends(physical_hypertable_converter),
) -> dict:
    """Reconcile each requested row and return a per-table result envelope."""
    started = perf_counter()
    requested = list(dict.fromkeys(payload.meta_table_uids))
    if set(payload.authored_metadata or {}) - set(requested):
        raise HTTPException(status_code=422, detail="Authored metadata must name requested MetaTables.")
    removed = set(payload.removed_meta_table_uids)
    renames = payload.renamed_meta_tables
    if set(renames) - set(requested) or set(renames) & removed or (
            payload.alembic_version_meta_table_uid in renames):
        raise HTTPException(status_code=422, detail=(
            "Renamed MetaTables must be requested, not removed, and not the version table."))
    if set(payload.renamed_columns) - set(requested) or set(payload.renamed_columns) & removed:
        raise HTTPException(status_code=422, detail=(
            "MetaTables with renamed columns must be requested and not removed."))
    if set(payload.time_index_profiles) - set(requested) or set(payload.time_index_profiles) & removed:
        raise HTTPException(status_code=422, detail=(
            "MetaTables with a declared time-index profile must be requested and not removed."))
    guards = {
        "migration_package": payload.migration_package,
        "migration_namespace": payload.migration_namespace,
        "migration_provider_key": payload.migration_provider_key or (
            f"{payload.migration_package}:{payload.migration_namespace}"
            if payload.migration_package and payload.migration_namespace else None
        ),
    }
    version_root = payload.alembic_version_meta_table_uid
    admission = _admit(session, payload, actor, requested, guards, lock=False)
    source, snapshots = None, {}
    for attempt in range(1, INSPECTION_ATTEMPTS + 1):
        if not admission.eligible:
            break
        # Only admitted bindings reach the physical inspector. It runs before the catalog
        # lock, which every data request waits for, so what it found is used only if the
        # catalog still says the same once the lock is held (MetaTables #206).
        inspected = admission.bindings
        source, snapshots = _inspect(session, sources, physical_introspect, admission.source_uid, inspected)
        lock_catalog(session)
        admission = _admit(session, payload, actor, requested, guards, lock=True)
        changed = [uid for uid, binding in admission.bindings.items() if inspected.get(uid) != binding]
        if not changed:
            break
        logger.info("Managed finalization: %s tables changed during their inspection, attempt %s of %s",
                    len(changed), attempt, INSPECTION_ATTEMPTS)
        if attempt < INSPECTION_ATTEMPTS:
            session.rollback()  # releases the lock for the next inspection
            continue
        for entry in [entry for entry in admission.eligible if entry[0] in changed]:
            uid, table, previous, specialization = entry
            admission.eligible.remove(entry)
            admission.renaming.pop(uid, None)
            admission.rows.append(_row(table, uid, previous=previous, specialization=specialization, error={
                "code": "table_changed_during_inspection",
                "detail": "The MetaTable kept changing while its table was inspected. Run the upgrade again."}))
    rows, eligible, renaming, source_uid = (
        admission.rows, admission.eligible, admission.renaming, admission.source_uid)
    for uid, table, previous, specialization in list(eligible):
        if (rename := renaming.get(uid)) is None:
            continue
        old = snapshots.get((table.physical_schema, rename.from_table_name))
        new = snapshots.get((table.physical_schema, rename.table_name))
        error = None
        if not (isinstance(old, PhysicalIntrospectionError) and old.code == "physical_table_not_found"):
            error = {"code": "rename_source_present", "detail": (
                f"{rename.from_table_name} still exists, so it was not renamed to {rename.table_name}.")}
        elif not isinstance(new, dict):
            error = {"code": "rename_target_missing", "detail": (
                f"{rename.from_table_name} was renamed to {rename.table_name}, which does not exist.")}
        if error is not None:
            eligible.remove((uid, table, previous, specialization))
            rows.append(_row(table, uid, previous=previous, specialization=specialization, error=error))
            continue
        # The uid, grants, namespaces, labels, updates and runs stay; only the binding moves.
        for holder in session.scalars(select(MetaTable).where(
                MetaTable.data_source_uid == table.data_source_uid,
                MetaTable.physical_schema == table.physical_schema,
                MetaTable.physical_table_name == rename.table_name,
                MetaTable.provisioning_status == "reserved")):
            session.delete(holder)
        session.flush()
        table.physical_table_name = rename.table_name
        contract = table.table_contract if isinstance(table.table_contract, dict) else {}
        if isinstance(contract.get("physical"), dict):
            table.table_contract = {
                **contract, "physical": {**contract["physical"], "table_name": rename.table_name}}
    projections = load_contract_projections(session, [uid for uid, *_ in eligible])
    # Foreign-key targets and their key columns are read once for the batch (#63).
    registered = defaultdict(list)
    names = set().union(*(foreign_key_target_names(snapshot) for snapshot in snapshots.values()
                          if isinstance(snapshot, dict)))
    if names:
        for target in session.scalars(select(MetaTable).where(
                MetaTable.data_source_uid == source_uid, MetaTable.physical_table_name.in_(names))):
            registered[target.physical_table_name].append(target)
    shapes, corrected = {}, []
    reconcile_started, written = perf_counter(), 0
    for uid, table, previous, specialization in eligible:
        try:
            snapshot = snapshots[(table.physical_schema, table.physical_table_name)]
            if isinstance(snapshot, PhysicalIntrospectionError):
                raise snapshot
        except PhysicalIntrospectionError as exc:
            logger.warning("Physical table introspection failed during finalization", exc_info=True)
            if exc.code == "physical_table_not_found":
                # Absence is never evidence of removal (MetaTables #50): only a table
                # the request names as removed loses its binding, never the root.
                if uid != version_root and uid in removed:
                    rows.append(_row(table, uid, previous=previous, specialization=specialization,
                                     finalized=True, deleted=True))
                    session.delete(table)
                else:
                    rows.append(_row(table, uid, previous=previous, specialization=specialization,
                                     error=_missing_error(uid == version_root, exc.other_schemas)))
                continue
            detail = (
                "The MetaTables login can't read this table's full shape."
                if exc.code == "physical_table_inaccessible" else "Physical introspection failed."
            )
            rows.append(_row(table, uid, previous=previous, specialization=specialization, exists=True,
                             error={"code": exc.code, "detail": detail}))
            continue
        if snapshot.get("owner_reachable") is False:
            # Grant reconciliation must re-own platform-managed tables (ADR 0007).
            rows.append(_row(table, uid, previous=previous, specialization=specialization, exists=True,
                             error={"code": "physical_table_inaccessible",
                                    "detail": "The table's owner is a role the MetaTables login can't use."}))
            continue
        column_renames = payload.renamed_columns.get(uid) or {}
        physical_columns = {str(item.get("name")) for item in snapshot.get("columns") or ()
                            if isinstance(item, dict)}
        if missing := sorted(set(column_renames.values()) - physical_columns):
            rows.append(_row(table, uid, previous=previous, specialization=specialization, exists=True,
                             error={"code": "column_rename_target_missing", "detail": (
                                 f"Columns were renamed to {', '.join(missing)}, which "
                                 f"{table.physical_table_name} does not have.")}))
            continue
        try:
            authored = (payload.authored_metadata or {}).get(uid)
            contract = contract_from_physical_snapshot(
                session=session, table=table, snapshot=snapshot,
                authored_metadata=authored.model_dump(exclude_unset=True, exclude=NOT_IN_CONTRACT) if authored else None,
                registered=registered, renamed_columns=column_renames,
            )
            # The profile names the table's time and index columns; a revision renames them
            # only with the columns (ADR 0039). One naming a column the table lacks is refused.
            profile_changes = {}
            if specialization is not None and column_renames:
                profile_changes = {
                    "time_index_name": column_renames.get(
                        specialization.time_index_name, specialization.time_index_name),
                    "index_names": [column_renames.get(name, name)
                                    for name in specialization.index_names or ()],
                    "storage_layout": rename_storage_layout(specialization.storage_layout, column_renames),
                    "index_stats": _renamed_column_stats(specialization.index_stats, column_renames),
                }
                profile_changes = {field: value for field, value in profile_changes.items()
                                   if getattr(specialization, field) != value}
            declared = payload.time_index_profiles.get(uid)
            stored_names = profile_changes.get("index_names", getattr(specialization, "index_names", None))
            if specialization is not None and declared is not None and declared.index_names != stored_names:
                if not profile_is_stale(contract, stored_names or (), declared.index_names):
                    rows.append(_row(table, uid, previous=previous, specialization=specialization,
                                     exists=True, error={"code": "time_index_key_missing", "detail": (
                                         f"The model declares the time-index columns "
                                         f"{', '.join(declared.index_names)}, and the profile names "
                                         f"{', '.join(stored_names or ())}. The profile is corrected only "
                                         f"when {table.physical_table_name} has a unique key over the "
                                         "declared columns and none over the others.")}))
                    continue
                contract, profile_changes = corrected_time_index_profile(
                    contract, specialization, declared.model_dump(exclude_none=True))
                corrected.append(uid)
            targets = resolved_foreign_key_targets(
                session, data_source_uid=table.data_source_uid, contract=contract,
                source_table_uid=uid, shapes=shapes,
            )
            replace_projection = not contract_projection_matches(projections[uid], contract, targets)
            updates = {
                "contract_version": contract["version"],
                "physical_schema": contract["physical"]["schema"] or table.physical_schema,
                "provisioning_status": "active",
                "protect_from_deletion": True,
            }
            if authored is not None and authored.description and authored.description.strip():
                updates["description"] = authored.description
            if authored is not None:
                updates.update(authored.model_dump(
                    include={"concept_name", "example_queries"}, exclude_unset=True))
            if not same_contract_state(table.table_contract, contract):
                updates["table_contract"] = contract
            if not same_contract_state(table.introspection_snapshot, snapshot):
                updates["introspection_snapshot"] = snapshot
            authoring = contract.get("authoring") or {}
            has_time_profile = (
                contract.get("table_kind") == "time_indexed"
                or isinstance(authoring, dict) and isinstance(authoring.get("time_indexed"), dict)
            )
            if specialization is not None:
                profile_names = profile_changes.get("index_names", specialization.index_names)
            elif has_time_profile and isinstance(authoring, dict):
                profile_names = (authoring.get("time_indexed") or {}).get("index_names")
            else:
                profile_names = None
            if lacking := [name for name in profile_names or () if name not in physical_columns]:
                rows.append(_row(table, uid, previous=previous, specialization=specialization,
                                 exists=True, error={"code": "time_index_column_missing", "detail": (
                                     f"The time-index profile names {', '.join(lacking)}, which "
                                     f"{table.physical_table_name} does not have. A revision renames "
                                     "a time or index column with op.alter_column(..., "
                                     "new_column_name=...). If an upgrade before 0.1.94 changed "
                                     "the table's key, upgrade with client 0.1.97 or later, "
                                     "which corrects the profile.")}))
                continue
            new_specialization = None
            if specialization is None and has_time_profile:
                spec = time_index_spec_from_contract({}, contract)
                new_specialization = TimeIndexTable(
                    meta_table_uid=uid,
                    time_index_name=spec.time_index_name,
                    index_names=list(spec.index_names),
                    storage_layout=spec.normalized_layout(),
                    cadence=spec.cadence,
                )
                updates["kind"] = "time_index"
            if "alembic_revision" in payload.model_fields_set:
                updates["alembic_revision"] = payload.alembic_revision
            if version_root is not None and uid != version_root:
                updates["alembic_version_meta_table_uid"] = version_root
            # Do not dirty equal-valued rows: pre-flush hooks see assignments
            # before SQLAlchemy decides whether they need an UPDATE.
            changes = {field: value for field, value in updates.items() if getattr(table, field) != value}
            cadence_changed = (
                specialization is not None
                and authored is not None
                and "cadence" in authored.model_fields_set
                and specialization.cadence != authored.cadence
            )
            labels = authored.labels if authored is not None else None
            namespaces = authored.namespaces if authored is not None else None
            if namespaces is not None and guards["migration_provider_key"] is None:
                # Only the table's own provider decides its namespaces (ADR 0028).
                raise CatalogAccessError(
                    "provider_required",
                    "Declared namespaces are applied only by a finalization that names the table's "
                    "migration provider.")
            # Only a table with catalog writes needs a savepoint (two round trips).
            writes = bool(replace_projection or changes or labels or new_specialization is not None
                          or namespaces is not None or cadence_changed or profile_changes)
            written += writes
            with session.begin_nested() if writes else nullcontext():
                if replace_projection:
                    shapes.clear()
                    session.execute(delete(MetaTableForeignKey).where(MetaTableForeignKey.source_table_uid == uid))
                    session.execute(delete(MetaTableIndex).where(MetaTableIndex.meta_table_uid == uid))
                    session.execute(delete(MetaTableColumn).where(MetaTableColumn.meta_table_uid == uid))
                    session.flush()
                if labels:
                    LabelRepository(session).mutate_target(
                        kind="meta_table", target_uid=uid, mode="replace",
                        names=labels, created_by_user_uid=actor.user_uid,
                    )
                if namespaces is not None:
                    reconcile_declared_namespaces(session, actor, table, namespaces)
                if new_specialization is not None:
                    specialization = new_specialization
                    session.add(specialization)
                if cadence_changed:
                    specialization.cadence = authored.cadence
                for field, value in profile_changes.items():
                    setattr(specialization, field, value)
                for field, value in changes.items():
                    setattr(table, field, value)
                convert_time_index_table(source, table, specialization, convert=make_hypertable)
                if replace_projection:
                    materialize_contract_projection(
                        session, table=table, contract=contract, foreign_key_targets=targets
                    )
            check_table_security_on_commit(session, table)
            rows.append(_row(table, uid, previous=previous, specialization=specialization,
                             exists=True, finalized=previous != "active"))
        except CatalogAccessError as exc:
            # A refused namespace says who to ask; the table keeps its namespaces.
            rows.append(_row(table, uid, previous=previous, specialization=specialization, exists=True,
                             error=exc.detail))
            continue
        except LastNamespaceError as exc:
            rows.append(_row(table, uid, previous=previous, specialization=specialization, exists=True,
                             error={"code": exc.code, "detail": str(exc)}))
            continue
        except (CatalogInvariantError, ContractValidationError, StorageLayoutValidationError,
                LabelInvariantError, IntegrityError) as exc:
            logger.warning("Physical table contract could not be reconciled", exc_info=True)
            rows.append(_row(
                table, uid, previous=previous, specialization=specialization, exists=True,
                error={
                    "code": getattr(exc, "code", "physical_contract_reconciliation_failed"),
                    "detail": "Physical table contract could not be reconciled.",
                },
            ))
            continue
        except (TimescaleError, PhysicalConnectionUnavailable) as exc:
            logger.warning("TimescaleDB hypertable could not be created", exc_info=True)
            rows.append(_row(
                table, uid, previous=previous, specialization=specialization, exists=True,
                error={
                    "code": getattr(exc, "code", "data_source_unavailable"),
                    "detail": "The TimescaleDB hypertable could not be created.",
                },
            ))
            continue
    logger.info("Managed finalization: reconciling %s tables (%s with catalog writes) took %.3fs",
                len(eligible), written, perf_counter() - reconcile_started)
    commit_started = perf_counter()
    try:
        session.commit()
    except (IntegrityError, SQLAlchemyError) as exc:
        session.rollback()
        raise HTTPException(status_code=503, detail="MetaTables catalog is unavailable.") from exc
    finally:
        logger.info("Managed finalization: commit and security refresh took %.3fs",
                    perf_counter() - commit_started)
    by_uid = {row["meta_table_uid"]: row for row in rows}
    for uid in corrected:
        if by_uid[str(uid)]["error"] is None:
            _rebuild_statistics(session, sources, source_uid, actor, uid)
    if guards["migration_provider_key"] is not None:
        # A deployment without changes is one too: its concepts are sent again (ADR 0041).
        table_events.announce_deployment(guards["migration_provider_key"])
    rows = [by_uid[str(uid)] for uid in requested]
    finalized_count = sum(row["finalized"] for row in rows)
    active_count = sum(row["provisioning_status"] == "active" for row in rows)
    reserved_count = sum(row["provisioning_status"] == "reserved" for row in rows)
    failed_count = sum(row["error"] is not None for row in rows)
    deleted_count = sum(row["deleted"] for row in rows)
    result = {
        "ok": failed_count == 0 and reserved_count == 0,
        "finalized_count": finalized_count,
        "active_count": active_count,
        "deleted_count": deleted_count,
        "reserved_count": reserved_count,
        "failed_count": failed_count,
        "tables": rows,
    }
    response.status_code = 200 if result["ok"] else 409
    logger.info("Managed finalization: %s tables, %s failures, total %.3fs",
                len(requested), failed_count, perf_counter() - started)
    return result
