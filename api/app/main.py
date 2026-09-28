"""FastAPI entrypoint discovered from the CodeRepository's top-level api directory."""

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from api.app.runtime import RuntimeConfig, RuntimeState, check_local_request, initialize_runtime
from api.app.routes.contract_validation import router as contract_validation_router
from api.app.routes.column_search import router as column_search_router
from api.app.routes.schema_graph import router as schema_graph_router
from api.app.routes.table_introspection import router as table_introspection_router
from api.app.routes.table_filter import router as table_filter_router
from api.app.routes.table_patch import router as table_patch_router
from api.app.routes.time_index_stats import router as time_index_stats_router
from api.app.routes.update_constants import router as update_constants_router
from api.app.routes.update_details import (
    batch_router as batch_update_details_router,
    router as update_details_router,
)
from api.app.routes.update_graph import router as update_graph_router
from api.app.routes.update_registration import router as update_registration_router
from api.app.routes.update_runs import (
    execution_router as update_execution_router,
    router as update_runs_router,
)
from api.app.routes.update_statistics import router as update_statistics_router
from api.app.routes.update_index_statistics import router as update_index_statistics_router
from api.app.routes.update_batch import router as update_batch_router
from api.app.routes.time_index_reads import router as time_index_reads_router
from api.app.routes.time_index_delete import router as time_index_delete_router
from api.app.routes.update_chunk_insert import router as update_chunk_insert_router
from api.app.routes.table_delete import router as table_delete_router
from api.app.routes.managed_finalize import router as managed_finalize_router


def create_app(config: RuntimeConfig | None = None) -> FastAPI:
    selected = config or RuntimeConfig.from_environment()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        _app.state.runtime = initialize_runtime(selected)
        yield

    service = FastAPI(lifespan=lifespan)
    service.state.runtime = RuntimeState(config=selected)

    @service.middleware("http")
    async def local_request_guard(request: Request, call_next):
        try:
            check_local_request(request, request.app.state.runtime)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        return await call_next(request)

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

    @service.get("/")
    async def hello() -> dict[str, str]:
        return {"message": "Hello, world!"}

    return service


app = create_app()
