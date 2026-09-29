"""Application DataSource registration and secret-free management responses."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from api.app.auth.boundary import require_admin_actor, trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.catalog_data_sources import (
    MSSQLConfiguration,
    MySQLConfiguration,
    PostgreSQLConfiguration,
    SourceConfiguration,
    capabilities_for,
    parse_configuration,
    resolve_source,
)
from api.backend.integrations.runtime_binding import RuntimeBindingError, RuntimeStorageBinding
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from api.backend.integrations.source_validation import validate_connection
from api.backend.persistence.locking import lock_catalog
from api.backend.persistence.models import DataSource, MetaTable, PhysicalOperation


def runtime_binding(request: Request) -> RuntimeStorageBinding:
    return request.app.state.runtime.binding

class SourceRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_validation(request):
            try:
                return await handler(request)
            except RuntimeBindingError as exc:
                raise HTTPException(409, exc.code) from None
            except RequestValidationError as exc:
                # A caller may accidentally submit a password instead of its UID.
                # Keep field diagnostics without echoing the submitted values.
                detail = [{key: error[key] for key in ("loc", "msg", "type")}
                          for error in exc.errors()]
                raise HTTPException(422, detail) from None
        return safe_validation


router = APIRouter(prefix="/data-sources", tags=["DataSources"], route_class=SourceRoute)


class SourceCreateBase(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    display_name: str = Field(min_length=1, max_length=255)
    storage_access_mode: Literal["read_write", "read_only", "disabled"] = "read_write"
    is_default: bool = False


class PostgreSQLSourceCreate(SourceCreateBase):
    class_type: Literal["postgresql", "timescale_db"]
    configuration: PostgreSQLConfiguration


class MySQLSourceCreate(SourceCreateBase):
    class_type: Literal["mysql"]
    configuration: MySQLConfiguration


class MSSQLSourceCreate(SourceCreateBase):
    class_type: Literal["mssql"]
    configuration: MSSQLConfiguration


SourceCreate = Annotated[
    PostgreSQLSourceCreate | MySQLSourceCreate | MSSQLSourceCreate,
    Field(discriminator="class_type"),
]


class SourcePatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    display_name: str | None = Field(default=None, min_length=1, max_length=255)
    configuration: dict | None = Field(default=None, description="Complete replacement configuration, validated against the registration's engine.")
    storage_access_mode: Literal["read_write", "read_only", "disabled"] | None = None
    is_default: bool | None = None


class SourceRecord(BaseModel):
    uid: UUID
    display_name: str
    class_type: str
    storage_access_mode: str
    status: str
    is_default: bool
    can_manage: bool
    created_at: datetime
    configuration: SourceConfiguration | None
    capabilities: list[str]


class SourcePage(BaseModel):
    count: int
    next: str | None
    previous: str | None
    results: list[SourceRecord]


def payload(row, actor, binding):
    binding.validate_source(row)
    owner = actor.is_admin
    return dict(uid=row.uid, display_name=row.display_name, class_type=row.class_type,
                storage_access_mode=row.storage_access_mode, status=row.status,
                is_default=row.is_default, can_manage=owner and binding.workspace is None and row.uid != binding.source_uid, created_at=row.created_at,
                configuration=row.configuration if owner and row.class_type != "sqlite" else None,
                capabilities=sorted(capabilities_for(row.class_type)))


def find_source(session, uid, actor, *, edit=False):
    row = session.get(DataSource, uid)
    if row is None:
        raise HTTPException(404, "DataSource not found.")
    if edit and not actor.is_admin:
        raise HTTPException(403, "Application administration requires platform admin access.")
    return row


def change_default(session, row, actor):
    if "supports_schema_migrations" not in capabilities_for(row.class_type):
        raise HTTPException(409, "This engine supports connection management only and cannot be the table-workflow default.")
    current = session.scalar(select(DataSource).where(DataSource.is_default.__eq__(True)))
    if current and getattr(current, "is_runtime", False) and current.uid != row.uid:
        raise HTTPException(409, "Select a different runtime DataSource in Settings; its catalog and storage must change together.")
    if current and current.uid != row.uid:
        current.is_default = False
        session.flush()
    row.is_default = True


def has_references(session, uid):
    tables = session.scalar(select(MetaTable.uid).where(MetaTable.data_source_uid == uid).limit(1))
    pending = session.scalar(select(PhysicalOperation.uid).where(
        PhysicalOperation.data_source_uid == uid,
        PhysicalOperation.status.in_(("planned", "running", "reconciliation_required")),
    ).limit(1))
    return tables is not None or pending is not None


@router.get("/", response_model=SourcePage)
def list_sources(request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                 session: Session = Depends(catalog_session), search: str = "",
                 limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                 binding: RuntimeStorageBinding = Depends(runtime_binding)):
    statement = select(DataSource)
    if search.strip():
        statement = statement.where(DataSource.display_name.ilike(f"%{search.strip()}%"))
    count = session.scalar(select(func.count()).select_from(statement.subquery()))
    rows = session.scalars(statement.order_by(DataSource.display_name, DataSource.uid)
                           .limit(limit).offset(offset)).all()
    return dict(count=count, results=[payload(row, actor, binding) for row in rows],
        next=str(request.url.include_query_params(offset=offset + limit, limit=limit)) if offset + limit < count else None,
        previous=str(request.url.include_query_params(offset=max(0, offset - limit), limit=limit)) if offset else None)


@router.post("/", response_model=SourceRecord, status_code=201)
def create_source(body: SourceCreate, actor: TrustedActorFacts = Depends(require_admin_actor),
                  session: Session = Depends(catalog_session),
                  binding: RuntimeStorageBinding = Depends(runtime_binding)):
    binding.require_source_management()
    lock_catalog(session)
    row = DataSource(created_by_user_uid=actor.user_uid,
                     **body.model_dump(mode="json", exclude={"is_default"}), is_default=False)
    session.add(row)
    session.flush()
    if body.is_default:
        change_default(session, row, actor)
    session.commit()
    return payload(row, actor, binding)


@router.get("/{uid}/", response_model=SourceRecord)
def retrieve_source(uid: UUID, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                    session: Session = Depends(catalog_session),
                    binding: RuntimeStorageBinding = Depends(runtime_binding)):
    return payload(find_source(session, uid, actor), actor, binding)


@router.patch("/{uid}/", response_model=SourceRecord)
def update_source(uid: UUID, body: SourcePatch, actor: TrustedActorFacts = Depends(require_admin_actor),
                  session: Session = Depends(catalog_session),
                  binding: RuntimeStorageBinding = Depends(runtime_binding)):
    binding.require_source_management()
    lock_catalog(session)
    row = find_source(session, uid, actor, edit=True)
    binding.validate_source(row)
    if row.uid == binding.source_uid:
        raise HTTPException(409, "Configure the runtime DataSource through Settings.")
    values = body.model_dump(mode="json", exclude_unset=True)
    if any(value is None for value in values.values()):
        raise HTTPException(422, "Source fields cannot be null.")
    config = values.get("configuration")
    if config is not None:
        if row.class_type == "sqlite":
            raise HTTPException(409, "Local SQLite paths are configured by the API launcher.")
        try:
            config = parse_configuration(row.class_type, config).model_dump(mode="json")
        except ValidationError as exc:
            # Never reflect submitted credential material in validation errors.
            raise HTTPException(422, exc.errors(include_input=False, include_context=False)) from None
        values["configuration"] = config
        if has_references(session, uid) and config["default_schema"] != row.configuration.get("default_schema", "public"):
            raise HTTPException(409, "A referenced DataSource's default schema cannot change.")
        row.status = "AVAILABLE"
    if values.pop("is_default", False):
        change_default(session, row, actor)
    elif body.is_default is False:
        row.is_default = False
    for name, value in values.items():
        setattr(row, name, value)
    session.commit()
    return payload(row, actor, binding)


@router.delete("/{uid}/", status_code=204)
def delete_source(uid: UUID, actor: TrustedActorFacts = Depends(require_admin_actor),
                  session: Session = Depends(catalog_session),
                  binding: RuntimeStorageBinding = Depends(runtime_binding)):
    binding.require_source_management()
    lock_catalog(session)
    row = find_source(session, uid, actor, edit=True)
    binding.validate_source(row)
    if row.is_default or has_references(session, uid):
        raise HTTPException(409, "Default or referenced DataSources cannot be removed.")
    session.delete(row)
    session.commit()
    return Response(status_code=204)


@router.post("/{uid}/validate/", response_model=SourceRecord)
def validate_source(uid: UUID, actor: TrustedActorFacts = Depends(require_admin_actor),
                    session: Session = Depends(catalog_session),
                    binding: RuntimeStorageBinding = Depends(runtime_binding)):
    binding.require_source_management()
    lock_catalog(session)
    row = find_source(session, uid, actor, edit=True)
    binding.validate_source(row)
    if row.uid == binding.source_uid:
        raise HTTPException(409, "Inspect the runtime DataSource through Settings.")
    if row.storage_access_mode == "disabled":
        raise HTTPException(409, "Enable the DataSource before validating it.")
    try:
        source = resolve_source(row, binding=binding)
        validate_connection(source)
    except DataSourceIntegrationError as exc:
        row.status = "FAILED"
        session.commit()
        if exc.code in {"mysql_driver_unavailable", "mssql_driver_unavailable"}:
            raise HTTPException(503, f"Install the {row.class_type} driver dependencies on the MetaTables API server.") from None
        raise HTTPException(503, "DataSource validation failed; check connection configuration and Secret access.") from None
    except Exception:
        row.status = "FAILED"
        session.commit()
        raise HTTPException(503, "DataSource validation failed; check connection configuration and Secret access.") from None
    row.status = "AVAILABLE"
    session.commit()
    return payload(row, actor, binding)


# The summary has the same presentation contract as the shared EntitySummary view.
from api.backend.presentation.data_source_summary import DataSourceSummary, data_source_summary


@router.get("/{uid}/summary/", response_model=DataSourceSummary, response_model_exclude_none=True)
def source_summary(uid: UUID, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                   session: Session = Depends(catalog_session),
                   binding: RuntimeStorageBinding = Depends(runtime_binding)):
    return data_source_summary(find_source(session, uid, actor), actor, binding)
