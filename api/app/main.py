"""MetaTables API application and route composition."""

from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.data_sources import router as data_sources_router
from api.app.routes.column_search import router as column_search_router
from api.app.routes.contract_validation import router as contract_validation_router
from api.app.routes.managed_finalize import router as managed_finalize_router
from api.app.routes.migration_connection import router as migration_connection_router
from api.app.routes.namespaces import router as namespaces_router
from api.app.routes.runtime_context import router as runtime_context_router
from api.app.routes.schema_graph import router as schema_graph_router
from api.app.routes.table_cascade import router as table_cascade_router
from api.app.routes.table_crud import router as table_crud_router
from api.app.routes.table_delete import router as table_delete_router
from api.app.routes.table_filter import router as table_filter_router
from api.app.routes.table_introspection import router as table_introspection_router
from api.app.routes.table_patch import router as table_patch_router
from api.app.routes.table_registration import router as table_registration_router
from api.app.routes.table_sql import router as table_sql_router
from api.app.routes.time_index_delete import router as time_index_delete_router
from api.app.routes.time_index_reads import router as time_index_reads_router
from api.app.routes.time_index_stats import router as time_index_stats_router
from api.app.routes.update_batch import router as update_batch_router
from api.app.routes.update_chunk_insert import router as update_chunk_insert_router
from api.app.routes.update_constants import router as update_constants_router
from api.app.routes.update_details import (
    batch_router as batch_update_details_router,
)
from api.app.routes.update_details import (
    router as update_details_router,
)
from api.app.routes.update_graph import router as update_graph_router
from api.app.routes.update_index_statistics import router as update_index_statistics_router
from api.app.routes.update_registration import router as update_registration_router
from api.app.routes.update_runs import (
    execution_router as update_execution_router,
)
from api.app.routes.update_runs import (
    router as update_runs_router,
)
from api.app.routes.update_statistics import router as update_statistics_router
from api.app.runtime import RuntimeConfig, RuntimeState, check_local_request, initialize_runtime
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.models import MetaTable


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


from api.app.routes.update_crud import router as update_crud_router


def create_app(config: RuntimeConfig | None = None) -> FastAPI:
    selected = config or RuntimeConfig.from_environment()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        _app.state.runtime = initialize_runtime(selected)
        yield

    service = FastAPI(title="MetaTables API", version="0.1.0", lifespan=lifespan)
    service.state.runtime = RuntimeState(config=selected)

    @service.middleware("http")
    async def local_request_guard(request: Request, call_next):
        try:
            check_local_request(request, request.app.state.runtime)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        return await call_next(request)

    service.include_router(data_sources_router)
    service.include_router(runtime_context_router)
    service.include_router(namespaces_router)
    service.include_router(contract_validation_router)
    service.include_router(column_search_router)
    service.include_router(schema_graph_router)
    service.include_router(table_introspection_router)
    service.include_router(table_filter_router)
    service.include_router(table_patch_router)
    service.include_router(time_index_stats_router)
    service.include_router(update_constants_router)
    service.include_router(update_details_router)
    service.include_router(batch_update_details_router)
    service.include_router(update_graph_router)
    service.include_router(update_registration_router)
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
    service.include_router(table_registration_router)
    service.include_router(table_cascade_router)
    for inherited in (contract_validation_router, column_search_router, schema_graph_router,
                      table_introspection_router, table_filter_router, table_patch_router,
                      table_delete_router, managed_finalize_router, table_sql_router,
                      migration_connection_router, table_cascade_router):
        service.include_router(time_index_aliases(inherited))
    service.include_router(table_crud_router)
    service.include_router(update_crud_router)

    @service.get("/")
    async def hello() -> dict[str, str]:
        return {"message": "Hello, world!"}

    return service


app = create_app()
