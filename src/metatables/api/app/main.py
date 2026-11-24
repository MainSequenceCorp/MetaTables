"""MetaTables API application and route composition."""

import os
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from mainsequence.server.fastapi import install_request_identity
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import active_catalog_factory, catalog_session
from metatables.api.app.error_logging import configure_logging, log_translated
from metatables.api.app.routes.column_search import router as column_search_router
from metatables.api.app.routes.contract_validation import router as contract_validation_router
from metatables.api.app.routes.data_sources import router as data_sources_router
from metatables.api.app.routes.managed_finalize import router as managed_finalize_router
from metatables.api.app.routes.migration_connection import router as migration_connection_router
from metatables.api.app.routes.namespaces import router as namespaces_router
from metatables.api.app.routes.run_logs import router as run_logs_router
from metatables.api.app.routes.runtime_context import router as runtime_context_router
from metatables.api.app.routes.schema_graph import router as schema_graph_router
from metatables.api.app.routes.table_cascade import router as table_cascade_router
from metatables.api.app.routes.table_crud import router as table_crud_router
from metatables.api.app.routes.table_delete import router as table_delete_router
from metatables.api.app.routes.table_filter import router as table_filter_router
from metatables.api.app.routes.table_import import router as table_import_router
from metatables.api.app.routes.table_import import source_router as source_relations_router
from metatables.api.app.routes.table_introspection import router as table_introspection_router
from metatables.api.app.routes.table_patch import router as table_patch_router
from metatables.api.app.routes.table_registration import router as table_registration_router
from metatables.api.app.routes.table_search import router as table_search_router
from metatables.api.app.routes.table_search_document import router as table_search_document_router
from metatables.api.app.routes.table_sql import router as table_sql_router
from metatables.api.app.routes.table_update_pipeline import router as table_update_pipeline_router
from metatables.api.app.routes.time_index_delete import router as time_index_delete_router
from metatables.api.app.routes.time_index_reads import router as time_index_reads_router
from metatables.api.app.routes.time_index_stats import router as time_index_stats_router
from metatables.api.app.routes.timescale_policies import router as timescale_policies_router
from metatables.api.app.routes.update_batch import router as update_batch_router
from metatables.api.app.routes.update_chunk_insert import router as update_chunk_insert_router
from metatables.api.app.routes.update_constants import router as update_constants_router
from metatables.api.app.routes.update_details import (
    batch_router as batch_update_details_router,
)
from metatables.api.app.routes.update_details import (
    router as update_details_router,
)
from metatables.api.app.routes.update_graph import router as update_graph_router
from metatables.api.app.routes.update_index_statistics import (
    router as update_index_statistics_router,
)
from metatables.api.app.routes.update_registration import router as update_registration_router
from metatables.api.app.routes.update_runs import (
    execution_router as update_execution_router,
)
from metatables.api.app.routes.update_runs import (
    router as update_runs_router,
)
from metatables.api.app.routes.update_statistics import router as update_statistics_router
from metatables.api.app.runtime import (
    RuntimeConfig,
    RuntimeState,
    check_local_request,
    initialize_runtime,
)
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.models import MetaTable


def require_time_index_table(request: Request,
                             actor: TrustedActorFacts = Depends(trusted_actor_facts),
                             session: Session = Depends(catalog_session)):
    try:
        uid = UUID(request.path_params['table_uid'])
    except ValueError as exc:
        raise HTTPException(422, 'Invalid table UID.') from exc
    table = session.get(MetaTable, uid)
    if table is None or table.kind != 'time_index':
        raise HTTPException(404, 'TimeIndexMetaTable not found.')


def time_index_aliases(router):
    """Preserve the inherited MetaTable actions at the time-index client endpoint."""
    from fastapi import APIRouter
    aliases = APIRouter()
    for route in router.routes:
        if isinstance(route, APIRoute):
            aliases.add_api_route(
                route.path.replace('/meta-tables', '/time-index-meta-tables', 1),
                route.endpoint, methods=route.methods, response_model=route.response_model,
                status_code=route.status_code, tags=['TimeIndexMetaTables'],
                name='time_index_' + route.name,
                include_in_schema=route.include_in_schema,
                dependencies=[Depends(require_time_index_table)] if '{table_uid}' in route.path else [],
            )
    return aliases


from metatables.api.app.routes.update_crud import router as update_crud_router

# The platform projects caller-assertion trust configuration into every hosted
# FastAPI deployment. The SDK request identity and the platform launcher select
# their caller-authentication mode from these variables (ADR 0017).
PLATFORM_CALLER_AUTHENTICATION = (
    "MAINSEQUENCE_CALLER_AUTH_MODE",
    "APP_NAME",
    "FASTAPI_PUBLIC_BASE_URL",
    "MAINSEQUENCE_CALLER_ASSERTION_ISSUER",
    "MAINSEQUENCE_CALLER_ASSERTION_JWKS_URL",
)


def install_hosted_request_identity(service: FastAPI, config: RuntimeConfig) -> None:
    """Install the SDK request identity once on the platform-served hosted API.

    Local and developer runtimes admit requests through their loopback listener and
    private launcher token, with the SDK user resolved at startup; they never install
    it. The hosted API installs it when the platform's caller-authentication
    configuration is present and accepts only signed caller assertions. Without that
    configuration no caller is ever bound, so admission rejects every caller.
    """
    if config.local_mode or config.developer_mode:
        return
    if not any(os.environ.get(name) for name in PLATFORM_CALLER_AUTHENTICATION):
        return
    from metatables.api.app.auth.team_membership import TEAM_MEMBERSHIP_CACHE_SECONDS
    # Membership answers are reused for a day; writes and credentials ask sooner (SDK #225).
    install_request_identity(service, team_membership_cache_seconds=TEAM_MEMBERSHIP_CACHE_SECONDS)
    if service.state.mainsequence_request_identity["mode"] != "assertion":
        raise RuntimeError(
            "The hosted MetaTables API accepts only platform caller assertions. "
            "Use 'metatables serve --local' for local development."
        )


def create_app(config: RuntimeConfig | None = None) -> FastAPI:
    configure_logging()
    selected = config or RuntimeConfig.from_environment()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        _app.state.runtime = initialize_runtime(selected)
        from anyio import to_thread

        from metatables.api.backend.backends import connection_pool
        # Route handlers run on T threads. MCP tool calls keep their own threads: a
        # tool waits for its route calls, which need route threads (ADR 0022).
        to_thread.current_default_thread_limiter().total_tokens = connection_pool.concurrency()
        bootstrap = _app.state.runtime.bootstrap
        if bootstrap and bootstrap.status == "ready":
            from types import SimpleNamespace
            # initialize_runtime() just validated this candidate (MetaTables #55).
            bootstrap.activate(SimpleNamespace(app=_app), persist=False, inspected=True)
        control = getattr(_app.state, "runtime_control", None)
        if control is not None:
            control.started()
        from metatables.api.backend.search.worker import SearchIndexWorker
        search_worker = SearchIndexWorker(lambda: active_catalog_factory(_app))
        search_worker.start()
        counting = None
        if not (selected.local_mode or selected.developer_mode):
            import asyncio

            from metatables.api.app.connection_count import log_connection_counts
            # Each pod logs the runtime database's open connections (issue 47).
            counting = asyncio.create_task(log_connection_counts(lambda: active_catalog_factory(_app)))
        try:
            yield
        finally:
            if counting is not None:
                counting.cancel()
            search_worker.stop()
            if bootstrap:
                bootstrap.close()
            connection_pool.close_all()

    service = FastAPI(title="MetaTables API", version="0.1.0", lifespan=lifespan)
    from metatables.api.backend.backends.contracts import SQLExecutionError

    @service.exception_handler(StarletteHTTPException)
    async def http_error(request, error):
        log_translated(request, error, error.status_code)
        return await http_exception_handler(request, error)

    @service.exception_handler(SQLExecutionError)
    async def database_access_error(request, error):
        from metatables.api.backend.backends.connection_pool import CONNECTIONS_BUSY
        unavailable = error.code in {
            "sql_security_not_initialized", "sql_identity_secret_required",
            "sql_permission_reconciliation_pending", "sql_principal_permission_drift",
            CONNECTIONS_BUSY,
        } or error.code.endswith("outcome_unknown")
        log_translated(request, error, 503 if unavailable else 400)
        return JSONResponse(status_code=503 if unavailable else 400,
                            content={"detail": {"code": error.code, "detail": error.detail}},
                            headers={"Retry-After": "1"} if error.code == CONNECTIONS_BUSY else None)
    from metatables.api import request_timing
    from metatables.api.app.transfer import TransferMiddleware
    from metatables.contracts.transfer import TransferDeadlineError, TransferError

    # Added first, so innermost: a request's thread wait starts after caller
    # verification and data-request admission (issue 47).
    request_timing.install(service)
    service.add_middleware(TransferMiddleware)

    @service.exception_handler(TransferError)
    async def transfer_error(request, error):
        status_code = 408 if isinstance(error, TransferDeadlineError) else 413
        log_translated(request, error, status_code)
        return JSONResponse(status_code=status_code, content={"detail": {"code": str(error)}})

    service.state.runtime = RuntimeState(config=selected)
    from metatables.api.app.runtime_control import RuntimeControl
    service.state.runtime_control = RuntimeControl()
    from metatables.api.app.bootstrap import router as bootstrap_router
    from metatables.api.app.routes.access_map import router as access_map_router
    from metatables.api.app.routes.caller import router as caller_router
    from metatables.api.app.routes.security import router as security_router
    service.include_router(security_router)
    service.include_router(access_map_router)
    service.include_router(caller_router)
    service.include_router(bootstrap_router)

    @service.middleware("http")
    async def local_request_guard(request: Request, call_next):
        control = getattr(request.app.state, "runtime_control", None)
        try:
            check_local_request(request, request.app.state.runtime)
            if control is not None:
                control.enter(request)
        except HTTPException as exc:
            log_translated(request, exc, exc.status_code)
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        try:
            return await call_next(request)
        finally:
            if control is not None:
                control.leave()

    from metatables.api.app.runtime_control import router as runtime_control_router
    service.include_router(runtime_control_router)
    service.include_router(data_sources_router)
    service.include_router(runtime_context_router)
    service.include_router(namespaces_router)
    service.include_router(contract_validation_router)
    service.include_router(column_search_router)
    service.include_router(schema_graph_router)
    service.include_router(table_search_router)
    service.include_router(table_search_document_router)
    service.include_router(table_introspection_router)
    service.include_router(table_filter_router)
    service.include_router(table_patch_router)
    service.include_router(time_index_stats_router)
    service.include_router(timescale_policies_router)
    service.include_router(update_constants_router)
    service.include_router(update_details_router)
    service.include_router(batch_update_details_router)
    service.include_router(update_graph_router)
    service.include_router(table_update_pipeline_router)
    service.include_router(update_registration_router)
    service.include_router(run_logs_router)
    service.include_router(update_runs_router)
    service.include_router(update_execution_router)
    service.include_router(update_statistics_router)
    service.include_router(update_index_statistics_router)
    service.include_router(update_batch_router)
    service.include_router(time_index_reads_router)
    service.include_router(time_index_delete_router)
    service.include_router(update_chunk_insert_router)
    service.include_router(table_delete_router)
    service.include_router(managed_finalize_router)
    service.include_router(table_sql_router)
    service.include_router(migration_connection_router)
    service.include_router(table_import_router)
    service.include_router(source_relations_router)
    service.include_router(table_registration_router)
    service.include_router(table_cascade_router)
    for inherited in (contract_validation_router, column_search_router, schema_graph_router,
                      table_search_router, table_search_document_router,
                      table_introspection_router, table_filter_router, table_patch_router,
                      table_delete_router, managed_finalize_router, table_sql_router,
                      migration_connection_router, table_cascade_router):
        service.include_router(time_index_aliases(inherited))
    service.include_router(table_crud_router)
    service.include_router(update_crud_router)

    @service.get("/")
    async def hello() -> dict[str, str]:
        return {"message": "Hello, world!"}

    # Installed last, its middleware is the outermost application middleware:
    # callers are verified before local admission, transfer limits or any route.
    install_hosted_request_identity(service, selected)
    if getattr(service.state, "mainsequence_request_identity", None) is not None:
        # MCP tools are served inside the request identity, so only where it is installed.
        from metatables.api.app.mcp import install_metatables_mcp
        install_metatables_mcp(service)
    return service


def __getattr__(name: str) -> FastAPI:
    """Create the default app served as ``metatables.api.app.main:app`` on first use.

    Importing the factory, as the local worker, the hosted entrypoint and the
    reference scripts do, therefore builds no unused app and installs no request
    identity in processes that never serve it.
    """
    if name != "app":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    service = create_app()
    globals()["app"] = service
    return service
