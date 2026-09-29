"""Run deployment-approved Alembic providers inside the selected API database."""

from threading import RLock
from uuid import UUID

from alembic import command
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.configuration import DeploymentConfiguration
from api.app.routes.managed_finalize import FinalizeManagedRequest, finalize_managed
from api.app.routes.table_introspection import data_source_provider, physical_introspector
from api.app.routes.table_registration import ReservationRequest, _registration
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.locking import lock_catalog
from api.backend.persistence.physical_operations import PhysicalOperationRepository

router = APIRouter(prefix="/application-migrations", tags=["Runtime"])
# Alembic's command environment is process-global, so serialize provider runs.
_execution_lock = RLock()


class UpgradeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(min_length=1, max_length=128)


@router.post("/upgrade/")
def upgrade_application(payload: UpgradeRequest, request: Request,
                        actor: TrustedActorFacts = Depends(trusted_actor_facts),
                        session: Session = Depends(catalog_session),
                        sources=Depends(data_source_provider)):
    deployment = DeploymentConfiguration.load(request.app.state.runtime.config.configuration_path)
    reference = deployment.application_migration_providers.get(payload.provider)
    if reference is None:
        raise HTTPException(404, "This migration provider is not enabled by the API deployment.")
    with _execution_lock:
        try:
            return _upgrade(reference, payload.provider, actor, session, sources,
                            request.app.state.runtime.binding.source_uid)
        except HTTPException:
            session.rollback()
            raise
        except Exception:
            session.rollback()
            raise HTTPException(409, "Application migration failed. Inspect the API migration journal before retrying.") from None


def _upgrade(reference, alias, actor, session, sources, runtime_source_uid):
    # These helpers build authoring contracts/configuration only. The server
    # never calls their client transport or issues a database credential.
    from metatables.migrations import (
        _collection_create_row_from_registration_request,
        alembic_config_for_provider,
        load_alembic_metatable_migration_provider,
    )

    migration = load_alembic_metatable_migration_provider(reference)
    source = sources.get(sources.default_uid())
    if source.uid != runtime_source_uid:
        raise HTTPException(409, "The default DataSource no longer matches the active runtime. Reactivate it in Settings.")
    source.capabilities.require_operation(operation="application_migration", access="write",
                                          capability="supports_schema_migrations")
    engine = session.get_bind()
    from api.backend.backends.registry import backend_for
    backend = backend_for(source)
    if backend.descriptor.dialect not in migration.supported_dialects:
        raise HTTPException(409, "This migration provider does not declare support for the selected database dialect.")
    config = alembic_config_for_provider(migration, sqlalchemy_url=str(engine.url))
    config.attributes["metatables_version_table_schema"] = backend.catalog.schema(migration.version_table_schema)
    config.set_main_option("sqlalchemy.echo", "false")
    heads = tuple(ScriptDirectory.from_config(config).get_heads())
    if len(heads) != 1:
        raise HTTPException(409, "The configured migration provider must have one reviewed head.")
    root_uid = None
    rows = []
    lock_catalog(session)
    models = [migration.alembic_registry, *dict.fromkeys(migration.metatable_models)]
    for index, model in enumerate(models):
        arguments = {"data_source_uid": str(source.uid), "protect_from_deletion": True}
        if index == 0:
            arguments.update(migration_package=migration.package,
                             migration_namespace=migration.migration_namespace,
                             migration_provider_key=migration.migration_provider_key)
        registration = model.build_registration_request(**arguments)
        row = _collection_create_row_from_registration_request(registration,
            migration_package=migration.package, migration_namespace=migration.migration_namespace,
            migration_provider_key=migration.migration_provider_key,
            alembic_version_meta_table_uid=str(root_uid) if root_uid else None, alembic_revision=None)
        item = ReservationRequest.model_validate(row)
        result, _ = _registration(item, indexed=bool(item.time_index_name), actor=actor,
                                  session=session, sources=sources, creator=None, introspector=None, reserve=True)
        table = result.table
        if (table.migration_provider_key != migration.migration_provider_key
                or table.schema_management_mode != "alembic_managed"
                or table.migration_package != migration.package
                or table.migration_namespace != migration.migration_namespace
                or table.alembic_version_meta_table_uid != root_uid):
            raise HTTPException(409, "Existing table belongs to a different migration provider.")
        if root_uid is None:
            root_uid = table.uid
        rows.append(table)
    # Persist reservations before physical work; finalization can be retried
    # against the same rows if physical work succeeded but reconciliation failed.
    repo = PhysicalOperationRepository(session)
    operation, _ = repo.plan(table_uid=root_uid, operation_kind="schema_migration",
                            idempotency_key=f"provider-head:{root_uid}:{heads[0]}", requested_by_user_uid=actor.user_uid)
    if operation.status in {"running", "reconciliation_required"}:
        raise HTTPException(409, "An earlier migration has an uncertain outcome; inspect its journal first.")
    if operation.status == "failed":
        repo.retry_failed(operation_uid=operation.uid)
    pending = operation.status == "planned"
    if pending:
        repo.start(operation_uid=operation.uid)
    session.commit()
    table_uids = [table.uid for table in rows]
    from api.backend.persistence.models import SQLSecurityState
    lock_catalog(session)
    session.get(SQLSecurityState, 1).ready = False
    session.info["sql_security_maintenance"] = True
    session.commit()
    try:
        with backend.catalog.application_migration_connection(engine) as connection:
            with backend.catalog.migration_guard(connection) as guard:
                lock_catalog(guard)
                if not all(GrantRepository(guard).may_access_table(table_uid=uid, actor=actor, edit=True)
                           for uid in table_uids):
                    raise HTTPException(403, "Writer access is required for every provider table.")
                # Never adopt an existing unversioned relation and stamp it.
                schema = backend.catalog.schema(migration.version_table_schema)
                inspector = inspect(connection)
                if not inspector.has_table(migration.version_table, schema=schema):
                    for model in migration.metatable_models:
                        table = model.__table__
                        table_schema = backend.catalog.schema(table.schema)
                        if inspector.has_table(table.name, schema=table_schema):
                            raise HTTPException(409, "Unversioned application tables exist; reconcile them before migration.")
                before = MigrationContext.configure(connection, opts={"version_table": migration.version_table,
                    "version_table_schema": schema}).get_current_heads()
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
    except Exception:
        session.rollback()
        if pending:
            repo.require_reconciliation(operation_uid=operation.uid)
            session.commit()
        raise
    if pending:
        repo.record_applied(operation_uid=operation.uid)
        session.commit()
    response = Response()
    result = finalize_managed(FinalizeManagedRequest(meta_table_uids=table_uids,
        migration_package=migration.package, migration_namespace=migration.migration_namespace,
        migration_provider_key=migration.migration_provider_key,
        alembic_version_meta_table_uid=root_uid, alembic_revision=heads[0]), response,
        actor=actor, session=session, sources=sources, physical_introspect=physical_introspector())
    if not result["ok"]:
        raise HTTPException(409, {"code": "migration_finalization_failed", "tables": result["tables"]})
    backend.access.initialize(session)
    session.commit()
    session.info.pop("sql_security_maintenance", None)
    return {"provider": alias, "data_source_uid": str(source.uid), "revision": heads[0],
            "migrated": before != heads, "tables": result["tables"]}
