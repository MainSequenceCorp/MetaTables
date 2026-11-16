"""One import plan and catalog reconciliation for every database backend."""

import logging
from copy import deepcopy

from sqlalchemy import delete, select

from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.backends.registry import backend_for
from metatables.api.backend.backends.relation_tables import (
    RelationContext,
    RelationError,
    bounded_json,
)
from metatables.api.backend.contracts.relation_import import ReadRelation
from metatables.api.backend.contracts.table_contracts import (
    ContractValidationError,
    normalize_table_contract,
)
from metatables.api.backend.operations.register_catalog import register_catalog_entry
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import (
    DataSource,
    MetaTable,
    MetaTableColumn,
    MetaTableForeignKey,
    MetaTableIndex,
)
from metatables.api.backend.persistence.projections import (
    materialize_contract_projection,
    resolved_foreign_key_targets,
)

logger = logging.getLogger(__name__)


def external_source(session, uid):
    row = session.get(DataSource, uid)
    if row is None:
        raise RelationError("data_source_not_found", 404)
    return not row.is_runtime


def discover_import_relations(session, sources, actor, source_uid, physical_schema=None):
    """List every visible name without reflecting columns or planning an import."""
    if not actor.user_active or not actor.is_admin:
        raise RelationError("source_import_requires_admin", 403)
    external = external_source(session, source_uid)
    source = sources.get(source_uid, purpose="relation_inspection")
    backend = backend_for(source)
    context = backend.tables.context_for_catalog(session, RelationContext.start())
    schema, visible = backend.tables.discover_relations(
        schema=physical_schema, context=context, external=external
    )
    existing = {
        row.physical_table_name: row
        for row in session.scalars(select(MetaTable).where(
            MetaTable.data_source_uid == source_uid, MetaTable.physical_schema == schema
        ))
    }
    grants = GrantRepository(session)
    relations = []
    for name, kind in sorted(visible.items(), key=lambda item: (item[0].casefold(), item[0])):
        row = existing.get(name)
        importable = row is None or (
            row.management_mode == "external_registered" and row.kind == "relational"
            and grants.may_access_table(table_uid=row.uid, actor=actor, action="tables.update")
        )
        relations.append(dict(
            name=name, relation_kind=kind,
            meta_table_uid=str(row.uid) if row else None,
            importable=importable,
            blocked_reason=None if importable else "existing_relation_not_editable_or_external",
        ))
    context.remaining()
    return bounded_json(dict(data_source_uid=str(source_uid), physical_schema=schema,
                             relations=relations), 8_388_608, "relation_discovery_limit_exceeded")


def import_relations(session, sources, actor, command):
    if not actor.user_active or not actor.is_admin:
        raise RelationError("source_import_requires_admin", 403)
    context = RelationContext.start()
    external = external_source(session, command.data_source_uid)
    source = sources.get(command.data_source_uid, purpose="relation_inspection")
    source_row = session.get(DataSource, source.uid)
    configuration = deepcopy(source_row.configuration)
    storage_access_mode = source_row.storage_access_mode
    backend = backend_for(source)
    context = backend.tables.context_for_catalog(session, context)
    excluded = set(command.exclude_relation_names)
    snapshots, failures, warnings = {}, {}, []
    with backend.tables.inspect_relations(
        schema=command.physical_schema, context=context, external=external
    ) as reader:
        schema, visible = reader.schema or "", reader.visible
        names = command.relation_names if command.relation_names is not None else list(visible)
        pending = [
            name for name in names
            if name not in excluded and (command.include_views or visible.get(name) != "view")
        ]
        visited = set()
        while pending:
            names = [name for name in dict.fromkeys(pending) if name not in visited]
            visited.update(names)
            if len(visited) > 200:
                raise RelationError("import_selection_limit_exceeded", 422)
            pending = []
            batch = reader.inspect(names)
            failures.update({name: exc.code for name, exc in batch.failures.items()})
            for name, snapshot in batch.snapshots.items():
                try:
                    contract(snapshot)
                except ContractValidationError:
                    logger.warning("Relation contract is unsupported", exc_info=True)
                    failures[name] = "unsupported_relation_contract"
                    continue
                snapshots[name] = snapshot
                if command.follow_foreign_keys:
                    for fk in snapshot["foreign_keys"]:
                        target = fk["target_table"]
                        if (
                            fk["target_schema"] == schema
                            and target in visible
                            and target not in excluded
                            and target not in visited
                            and (command.include_views or visible[target] != "view")
                        ):
                            pending.append(target)
            bounded_json(snapshots, 8_388_608, "import_metadata_limit_exceeded")
    existing = {
        row.physical_table_name: row
        for row in session.scalars(
            select(MetaTable).where(
                MetaTable.data_source_uid == source.uid, MetaTable.physical_schema == schema
            )
        )
    }
    grants = GrantRepository(session)
    for name in list(snapshots):
        row = existing.get(name)
        if row is not None and (
            row.management_mode != "external_registered"
            or row.kind != "relational"
            or not grants.may_access_table(table_uid=row.uid, actor=actor, action="tables.update")
        ):
            failures[name] = "existing_relation_not_editable_or_external"
            del snapshots[name]
    outcomes = []
    for name, snapshot in snapshots.items():
        old = existing.get(name)
        action = (
            "create"
            if old is None
            else "update"
            if command.refresh_existing and old.introspection_snapshot != snapshot
            else "unchanged"
        )
        outcomes.append(
            dict(
                name=name,
                relation_kind=snapshot["relation_kind"],
                status="would_" + action if action != "unchanged" else action,
                meta_table_uid=str(old.uid) if old else None,
            )
        )
    outcomes.extend(
        dict(
            name=name,
            relation_kind=visible.get(name),
            status="failed",
            error=code,
            meta_table_uid=None,
        )
        for name, code in failures.items()
    )
    stale = []
    if command.relation_names is None and not excluded and command.include_views and not failures:
        stale = [
            dict(meta_table_uid=str(row.uid), name=name, reason="not_visible_in_scan")
            for name, row in existing.items()
            if name not in visible
            and row.management_mode == "external_registered"
            and grants.may_access_table(table_uid=row.uid, actor=actor)
        ]
    result = dict(
        data_source_uid=str(source.uid),
        physical_schema=schema,
        namespace=command.namespace or f"external-{source.uid}",
        dry_run=command.dry_run,
        committed=False,
        relations=outcomes,
        warnings=warnings,
        stale=stale,
        ok=not failures,
    )
    for name, snapshot in snapshots.items():
        for fk in snapshot["foreign_keys"]:
            if fk["target_schema"] != schema or fk["target_table"] not in snapshots:
                warnings.append(
                    dict(code="foreign_key_target_not_imported", name=name, foreign_key=fk["name"])
                )
    if command.dry_run or (failures and command.strict):
        return finish(result)
    context.remaining()
    lock_catalog(session)
    session.refresh(source_row)
    if (
        source_row.configuration != configuration
        or source_row.storage_access_mode != storage_access_mode
        or source_row.status != "AVAILABLE"
    ):
        raise RelationError("source_changed_during_import")
    # Recheck the whole selection on a fresh read connection before publication.
    # Do not repeat permission probes or open one connection per relation.
    if snapshots:
        current = backend.tables.introspect_relations(
            schema=schema, names=list(snapshots), context=context, external=external,
            check_read=False,
        )
        if current != snapshots:
            raise RelationError("relation_changed_during_import")
    rows, changed = {}, {}
    for outcome in outcomes:
        name = outcome["name"]
        if name not in snapshots:
            continue
        snapshot = snapshots[name]
        registration = register_catalog_entry(
            session=session,
            actor=actor,
            source=source,
            payload=dict(
                data_source_uid=str(source.uid),
                management_mode="external_registered",
                physical_schema=schema,
                physical_table_name=name,
                namespaces=[result["namespace"]],
                table_contract=contract(snapshot),
            ),
            time_indexed=False,
            allow_new=True,
            update_metadata=False,
        )
        row = registration.table
        rows[name] = row
        if registration.created or (
            command.refresh_existing and row.introspection_snapshot != snapshot
        ):
            changed[name] = row
            row.table_contract = keep_catalog_descriptions(row, contract(snapshot), snapshot)
            row.introspection_snapshot = snapshot
            replace_projection(session, row, row.table_contract)
            outcome["status"] = "created" if registration.created else "updated"
        else:
            outcome["status"] = "unchanged"
        outcome["meta_table_uid"] = str(row.uid)
        if registration.namespaces_not_applied:
            # Importing a table again never changes its namespaces (ADR 0028).
            outcome["namespaces_not_applied"] = list(registration.namespaces_not_applied)
    for name, row in changed.items():
        value = deepcopy(row.table_contract)
        for fk in snapshots[name]["foreign_keys"]:
            target = rows.get(fk["target_table"]) if fk["target_schema"] == schema else None
            if target is None:
                continue
            item = dict(
                name=fk["name"],
                source_columns=fk["source_columns"],
                target_meta_table_uid=str(target.uid),
                target_columns=fk["target_columns"],
                on_delete=fk["on_delete"],
            )
            candidate = deepcopy(value)
            candidate["foreign_keys"].append(item)
            try:
                normalized = normalize_table_contract(
                    candidate, management_mode="external_registered"
                )
                resolved_foreign_key_targets(
                    session, data_source_uid=source.uid, contract=normalized
                )
            except ValueError:
                warnings.append(
                    dict(
                        code="foreign_key_projection_unavailable", name=name, foreign_key=fk["name"]
                    )
                )
            else:
                value = normalized
        row.table_contract = value
        replace_projection(session, row, value)
    validate_incoming_projections(session, changed.values())
    context.remaining()
    # Reserve report space for the bounded set of post-commit admission results.
    bounded_json(result, 800000, "import_report_limit_exceeded")
    session.commit()
    result["committed"] = True
    # External SELECT permission checks ran with the registered account. Runtime imports
    # must also prove their newly published caller permissions actually work.
    for outcome in outcomes:
        if outcome["name"] not in rows:
            continue
        outcome["read_status"] = "available"
        if external:
            continue
        try:
            row = rows[outcome["name"]]
            admission = backend.access.admit_relation_read(session, actor, row, external=False)
            backend.tables.read_relation(
                table=row, selection=ReadRelation(limit=1), admission=admission, context=context
            )
        except (SQLExecutionError, RelationError) as exc:
            # Metadata is already committed: preserve its identity and report
            # admission failures without suggesting an atomic rollback occurred.
            logger.warning("Imported relation is not readable", exc_info=True)
            outcome["read_status"] = "unavailable"
            warnings.append(dict(code=exc.code, name=outcome["name"]))
            result["ok"] = False
    return finish(result)


def keep_catalog_descriptions(row, value, snapshot):
    """Database comments fill only what the catalog does not already describe (ADR 0018)."""
    if not (row.description or "").strip() and snapshot.get("comment"):
        row.description = snapshot["comment"]
    previous = {column.get("name"): column for column in (row.table_contract or {}).get("columns") or ()}
    for column in value["columns"]:
        for key in ("label", "description", "logical_name"):
            if (previous.get(column["name"]) or {}).get(key):
                column[key] = previous[column["name"]][key]
    return value


def contract(snapshot):
    return normalize_table_contract(
        dict(
            physical=dict(
                schema=snapshot["schema_name"],
                table_name=snapshot["table_name"],
                relation_kind=snapshot["relation_kind"],
            ),
            columns=snapshot["columns"],
            indexes=snapshot["indexes"],
            foreign_keys=[],
        ),
        management_mode="external_registered",
    )


def replace_projection(session, row, value):
    for model, key in (
        (MetaTableColumn, "meta_table_uid"),
        (MetaTableIndex, "meta_table_uid"),
        (MetaTableForeignKey, "source_table_uid"),
    ):
        session.execute(
            delete(model).where(getattr(model, key) == row.uid),
            execution_options={"synchronize_session": "fetch"},
        )
    materialize_contract_projection(
        session,
        table=row,
        contract=value,
        foreign_key_targets=None,
    )


def validate_incoming_projections(session, rows):
    """Never publish a refreshed target that invalidates another catalog edge."""
    uids = [row.uid for row in rows]
    if not uids:
        return
    dependents = session.scalars(
        select(MetaTable)
        .join(
            MetaTableForeignKey,
            MetaTableForeignKey.source_table_uid == MetaTable.uid,
        )
        .where(MetaTableForeignKey.target_table_uid.in_(uids))
    ).unique()
    for dependent in dependents:
        try:
            resolved_foreign_key_targets(
                session,
                data_source_uid=dependent.data_source_uid,
                contract=dependent.table_contract,
            )
        except ValueError as exc:
            raise RelationError("dependent_relation_refresh_required") from exc


def refresh_snapshot(session, row, snapshot, actor):
    """Writer-authorized single-relation refresh using the same catalog projections."""
    value = keep_catalog_descriptions(row, contract(snapshot), snapshot)
    for fk in snapshot["foreign_keys"]:
        target = session.scalar(
            select(MetaTable).where(
                MetaTable.data_source_uid == row.data_source_uid,
                MetaTable.physical_schema == fk["target_schema"],
                MetaTable.physical_table_name == fk["target_table"],
            )
        )
        if target is None or not GrantRepository(session).may_access_table(
            table_uid=target.uid, actor=actor, action="tables.get_data"
        ):
            continue
        value["foreign_keys"].append(
            dict(
                name=fk["name"],
                source_columns=fk["source_columns"],
                target_meta_table_uid=str(target.uid),
                target_columns=fk["target_columns"],
                on_delete=fk["on_delete"],
            )
        )
    row.table_contract = normalize_table_contract(value, management_mode="external_registered")
    replace_projection(session, row, row.table_contract)
    validate_incoming_projections(session, [row])


def finish(result):
    result["counts"] = {
        status: sum(row["status"] == status for row in result["relations"])
        for status in ("would_create", "would_update", "created", "updated", "unchanged", "failed")
    }
    return bounded_json(result, 1_048_576, "import_report_limit_exceeded")


def read_relation(session, sources, actor, uid, selection):
    row = session.get(MetaTable, uid)
    if row is None or not GrantRepository(session).may_access_table(table_uid=uid, actor=actor, action="tables.get_data"):
        raise RelationError("relation_not_found", 404)
    if row.provisioning_status != "active":
        raise RelationError("relation_not_active")
    source = sources.get(row.data_source_uid, purpose="relation_read")
    backend = backend_for(source)
    external = external_source(session, source.uid)
    context = backend.tables.context_for_catalog(
        session, RelationContext.start(selection.statement_timeout_ms)
    )
    snapshot = backend.tables.introspect_relations(
        schema=row.physical_schema,
        names=[row.physical_table_name],
        context=context,
        external=external,
    )[row.physical_table_name]
    current_columns = {c["name"]: c["data_type"] for c in snapshot["columns"]}
    if any(c["name"] not in current_columns for c in row.table_contract["columns"]):
        raise RelationError("relation_shape_changed_refresh_required")
    previous = row.introspection_snapshot or {}
    previous_types = {c["name"]: c.get("backend_type") for c in previous.get("columns", [])}
    if previous.get("relation_kind") and any(
        previous_types.get(c["name"]) != c.get("backend_type")
        for c in snapshot["columns"]
        if c["name"] in previous_types
    ):
        raise RelationError("relation_shape_changed_refresh_required")
    if snapshot["relation_kind"] != row.table_contract.get("physical", {}).get(
        "relation_kind", "table"
    ):
        raise RelationError("relation_shape_changed_refresh_required")
    identity = backend.access.admit_relation_read(session, actor, row, external=external)
    return backend.tables.read_relation(
        table=row, selection=selection, admission=identity, context=context
    )
