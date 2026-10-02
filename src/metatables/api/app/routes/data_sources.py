"""Application DataSource registration and secret-free management responses."""

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import require_admin_actor, trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.source_passwords import password_configuration
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.catalog_data_sources import (
    MSSQLConfiguration,
    MySQLConfiguration,
    PostgreSQLConfiguration,
    SourceConfiguration,
    parse_configuration,
    resolve_source,
)
from metatables.api.backend.integrations.credential_store import CredentialStoreError, bind_store
from metatables.api.backend.integrations.runtime_binding import (
    RuntimeBindingError,
    RuntimeStorageBinding,
)
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.integrations.source_validation import validate_connection
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import DataSource, MetaTable, PhysicalOperation


def runtime_binding(request: Request) -> RuntimeStorageBinding:
    return request.app.state.runtime.binding


def registration_session(request: Request):
    """Metadata registration remains available before runtime initialization."""
    bootstrap = request.app.state.runtime.bootstrap
    if bootstrap is not None and not bootstrap.active:
        yield None
    else:
        yield from catalog_session(request)


def registrations():
    from metatables.api.app import source_registrations
    return source_registrations


def hosted_registry(request):
    # The saved registry holds Hosted registrations only; Local lists its catalog.
    runtime = request.app.state.runtime
    return runtime.bootstrap is not None and not runtime.config.local_mode


def saved_rows(request):
    if not hosted_registry(request):
        return {}
    store = registrations()
    return store.read_registry(store.registry_path(request))


def saved_source(uid, request, session):
    # Catalog records are authoritative once a DataSource has been materialized.
    return (session is None or session.get(DataSource, uid) is None) and str(uid) in saved_rows(request)


def remember_source(row, request):
    if hosted_registry(request):
        registrations().remember(row, request)

class SourceRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_validation(request):
            try:
                return await handler(request)
            except RuntimeBindingError as exc:
                raise HTTPException(409, exc.code) from None
            except CredentialStoreError as exc:
                raise HTTPException(503, exc.message) from None
            except RequestValidationError as exc:
                # Keep field diagnostics without echoing submitted credentials.
                detail = [{key: error[key] for key in ("loc", "msg", "type")}
                          for error in exc.errors()]
                raise HTTPException(422, detail) from None
        return safe_validation


router = APIRouter(prefix="/data-sources", tags=["DataSources"], route_class=SourceRoute)


class SourceCreateBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: Annotated[str, StringConstraints(strip_whitespace=True)] = Field(min_length=1, max_length=255)
    storage_access_mode: Literal["read_write", "read_only", "disabled"] = "read_write"
    is_default: bool = False
    password: SecretStr | None = Field(default=None, min_length=1, max_length=16384, exclude=True)
    tls_ca: SecretStr | None = Field(default=None, min_length=1, max_length=1048576, exclude=True)
    tls_certificate: SecretStr | None = Field(default=None, min_length=1, max_length=1048576, exclude=True)
    tls_key: SecretStr | None = Field(default=None, min_length=1, max_length=1048576, exclude=True)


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
    model_config = ConfigDict(extra="forbid")
    display_name: Annotated[str, StringConstraints(strip_whitespace=True)] | None = Field(default=None, min_length=1, max_length=255)
    configuration: dict | None = Field(default=None, description="Complete replacement configuration, validated against the registration's engine.")
    storage_access_mode: Literal["read_write", "read_only", "disabled"] | None = None
    is_default: bool | None = None
    password: SecretStr | None = Field(default=None, min_length=1, max_length=16384, exclude=True)
    tls_ca: SecretStr | None = Field(default=None, min_length=1, max_length=1048576, exclude=True)
    tls_certificate: SecretStr | None = Field(default=None, min_length=1, max_length=1048576, exclude=True)
    tls_key: SecretStr | None = Field(default=None, min_length=1, max_length=1048576, exclude=True)


def credential_fields(body):
    if bool(body.tls_certificate) != bool(body.tls_key):
        raise HTTPException(422, "Client TLS certificate and key must be supplied together.")
    if getattr(body, "class_type", None) == "mssql" and any((body.tls_ca, body.tls_certificate, body.tls_key)):
        raise HTTPException(422, "SQL Server uses its configured driver certificate validation.")
    return {"tls_ca_secret_uid": body.tls_ca, "tls_certificate_secret_uid": body.tls_certificate,
            "tls_key_secret_uid": body.tls_key}


def request_credentials(request, session=None, actor=None):
    return bind_store(request.app.state.runtime.credential_store, session, actor.user_uid if actor else None)


class SourceRecord(BaseModel):
    uid: UUID
    display_name: str
    class_type: str
    storage_access_mode: str
    status: str
    is_default: bool
    can_manage: bool
    can_import: bool = False
    created_at: datetime
    configuration: SourceConfiguration | None


class SourcePage(BaseModel):
    count: int
    next: str | None
    previous: str | None
    results: list[SourceRecord]


def payload(row, actor, binding, request=None):
    binding.validate_source(row)
    owner = actor.is_admin
    return dict(uid=row.uid, display_name=row.display_name, class_type=row.class_type,
                storage_access_mode=row.storage_access_mode, status=row.status,
                is_default=row.is_default, can_import=actor.is_admin, can_manage=owner and row.class_type != "sqlite" and row.uid != binding.source_uid and not selected_source(row.uid, request), created_at=row.created_at,
                configuration=row.configuration if owner and row.class_type != "sqlite" else None)


def selected_source(uid, request):
    if request is None or not hosted_registry(request):
        return False
    return registrations().selected_uid(request) == str(uid)


def protect_selection(uid, request):
    if selected_source(uid, request):
        raise HTTPException(409, "Select another runtime DataSource before editing or removing this one.")


def find_source(session, uid, actor, *, edit=False):
    row = session.get(DataSource, uid)
    if row is None:
        raise HTTPException(404, "DataSource not found.")
    if edit and not actor.is_admin:
        raise HTTPException(403, "Application administration requires platform admin access.")
    return row


def change_default(session, row, actor):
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


@router.post("/test-connection/")
def test_source_connection(body: SourceCreate, request: Request, actor: TrustedActorFacts = Depends(require_admin_actor)):
    """Probe draft settings without registering a source or persisting its password."""
    configuration = body.configuration.model_dump(mode="json")
    if body.password is not None:
        configuration["password_secret_uid"] = None
    tls = credential_fields(body)
    for field, value in tls.items():
        if value is not None:
            configuration[field] = None
    try:
        source = resolve_source(SimpleNamespace(uid=uuid4(), class_type=body.class_type,
            display_name=body.display_name, configuration=configuration, status="AVAILABLE",
            storage_access_mode="read_only"), request_credentials(request), binding=RuntimeStorageBinding())
        if body.password is not None:
            source = replace(source, connection=replace(source.connection, password=body.password.get_secret_value()))
        connection_tls = {name: value.get_secret_value() for name, value in
            (("tls_ca_certificate", body.tls_ca), ("tls_client_certificate", body.tls_certificate), ("tls_client_key", body.tls_key)) if value is not None}
        if connection_tls:
            source = replace(source, connection=replace(source.connection, **connection_tls))
        validate_connection(source)
    except CredentialStoreError as exc:
        raise HTTPException(503, exc.message) from None
    except DataSourceIntegrationError as exc:
        if exc.code in {"mysql_driver_unavailable", "mssql_driver_unavailable"}:
            raise HTTPException(503, f"Install the {body.class_type} driver dependencies on the MetaTables API server.") from None
        raise HTTPException(503, "Connection failed. Check the host, port, database name, credentials and TLS settings.") from None
    except Exception:
        raise HTTPException(503, "Connection failed. Check the host, port, database name, credentials and TLS settings.") from None
    return {"ok": True, "message": "Connection succeeded."}


@router.get("/", response_model=SourcePage)
def list_sources(request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                 session: Session | None = Depends(registration_session), search: str = "",
                 limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                 binding: RuntimeStorageBinding = Depends(runtime_binding)):
    store = registrations()
    records = {uid: store.view(row, actor, request) for uid, row in saved_rows(request).items()}
    if session is not None:
        for row in session.scalars(select(DataSource)):
            records[str(row.uid)] = payload(row, actor, binding, request)
    rows = sorted(records.values(), key=lambda row: (row["display_name"].lower(), str(row["uid"])))
    if search.strip():
        rows = [row for row in rows if search.strip().lower() in row["display_name"].lower()]
    count = len(rows)
    return dict(count=count, results=rows[offset:offset + limit],
        next=str(request.url.include_query_params(offset=offset + limit, limit=limit)) if offset + limit < count else None,
        previous=str(request.url.include_query_params(offset=max(0, offset - limit), limit=limit)) if offset else None)


@router.post("/", response_model=SourceRecord, status_code=201)
def create_source(body: SourceCreate, request: Request, actor: TrustedActorFacts = Depends(require_admin_actor),
                  session: Session | None = Depends(registration_session),
                  binding: RuntimeStorageBinding = Depends(runtime_binding)):
    if binding.workspace is not None and body.is_default:
        raise HTTPException(409, "Choose the runtime DataSource in Settings.")
    if session is None:
        if request.app.state.runtime.config.local_mode:
            raise CredentialStoreError("credential_catalog_uninitialized")
        return registrations().create_candidate(body, request, actor)
    binding.require_source_management()
    lock_catalog(session)
    values = body.model_dump(mode="json", exclude={"is_default"})
    with password_configuration(values["configuration"], body.password, request_credentials(request, session, actor), tls=credential_fields(body)) as prepared:
        values["configuration"] = prepared.values
        row = DataSource(created_by_user_uid=actor.user_uid, **values, is_default=False)
        session.add(row)
        session.flush()
        if body.is_default:
            change_default(session, row, actor)
        session.commit()
        prepared.mark_saved()
    remember_source(row, request)
    return payload(row, actor, binding, request)


@router.get("/{uid}/", response_model=SourceRecord)
def retrieve_source(uid: UUID, request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                    session: Session | None = Depends(registration_session),
                    binding: RuntimeStorageBinding = Depends(runtime_binding)):
    if saved_source(uid, request, session):
        return registrations().retrieve_candidate(uid, request, actor)
    if session is None:
        raise HTTPException(404, "DataSource not found.")
    return payload(find_source(session, uid, actor), actor, binding, request)


@router.patch("/{uid}/", response_model=SourceRecord)
def update_source(uid: UUID, body: SourcePatch, request: Request, actor: TrustedActorFacts = Depends(require_admin_actor),
                  session: Session | None = Depends(registration_session),
                  binding: RuntimeStorageBinding = Depends(runtime_binding)):
    protect_selection(uid, request)
    if saved_source(uid, request, session):
        return registrations().update_candidate(uid, body, request, actor)
    if session is None:
        raise HTTPException(404, "DataSource not found.")
    lock_catalog(session)
    row = find_source(session, uid, actor, edit=True)
    binding.require_source_management(row)
    binding.validate_source(row)
    if row.uid == binding.source_uid:
        raise HTTPException(409, "Configure the runtime DataSource through Settings.")
    values = body.model_dump(mode="json", exclude_unset=True)
    if any(value is None for value in values.values()):
        raise HTTPException(422, "Source fields cannot be null.")
    tls = credential_fields(body)
    if row.class_type == "mssql" and any(tls.values()):
        raise HTTPException(422, "SQL Server uses its configured driver certificate validation.")
    changed_credentials = body.password is not None or any(tls.values())
    config = values.get("configuration", row.configuration if changed_credentials else None)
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
    with password_configuration(values.get("configuration", row.configuration), body.password, request_credentials(request, session, actor), tls=tls) as prepared:
        if changed_credentials:
            values["configuration"] = prepared.values
        for name, value in values.items():
            setattr(row, name, value)
        session.commit()
        prepared.mark_saved()
    remember_source(row, request)
    return payload(row, actor, binding, request)


@router.delete("/{uid}/", status_code=204)
def delete_source(uid: UUID, request: Request, actor: TrustedActorFacts = Depends(require_admin_actor),
                  session: Session | None = Depends(registration_session),
                  binding: RuntimeStorageBinding = Depends(runtime_binding)):
    protect_selection(uid, request)
    if saved_source(uid, request, session):
        return registrations().delete_candidate(uid, request, actor)
    if session is None:
        raise HTTPException(404, "DataSource not found.")
    lock_catalog(session)
    row = find_source(session, uid, actor, edit=True)
    binding.require_source_management(row)
    binding.validate_source(row)
    if row.is_default or has_references(session, uid):
        raise HTTPException(409, "Default or referenced DataSources cannot be removed.")
    session.delete(row)
    session.commit()
    if hosted_registry(request):
        registrations().forget(uid, request)
    return Response(status_code=204)


@router.post("/{uid}/validate/", response_model=SourceRecord)
def validate_source(uid: UUID, request: Request, actor: TrustedActorFacts = Depends(require_admin_actor),
                    session: Session | None = Depends(registration_session),
                    binding: RuntimeStorageBinding = Depends(runtime_binding)):
    if saved_source(uid, request, session):
        return registrations().validate_candidate(uid, request, actor)
    if session is None:
        raise HTTPException(404, "DataSource not found.")
    lock_catalog(session)
    row = find_source(session, uid, actor, edit=True)
    binding.require_source_management(row)
    binding.validate_source(row)
    if row.uid == binding.source_uid:
        raise HTTPException(409, "Inspect the runtime DataSource through Settings.")
    if row.storage_access_mode == "disabled":
        raise HTTPException(409, "Enable the DataSource before validating it.")
    try:
        source = resolve_source(row, request_credentials(request, session, actor), binding=binding)
        validate_connection(source)
    except CredentialStoreError as exc:
        raise HTTPException(503, exc.message) from None
    except DataSourceIntegrationError as exc:
        row.status = "FAILED"
        session.commit()
        remember_source(row, request)
        if exc.code in {"mysql_driver_unavailable", "mssql_driver_unavailable"}:
            raise HTTPException(503, f"Install the {row.class_type} driver dependencies on the MetaTables API server.") from None
        raise HTTPException(503, "DataSource validation failed; check connection configuration and Secret access.") from None
    except Exception:
        row.status = "FAILED"
        session.commit()
        remember_source(row, request)
        raise HTTPException(503, "DataSource validation failed; check connection configuration and Secret access.") from None
    row.status = "AVAILABLE"
    session.commit()
    remember_source(row, request)
    return payload(row, actor, binding, request)


# The summary has the same presentation contract as the shared EntitySummary view.
from metatables.api.backend.presentation.data_source_summary import (
    DataSourceSummary,
    data_source_summary,
)


@router.get("/{uid}/summary/", response_model=DataSourceSummary, response_model_exclude_none=True)
def source_summary(uid: UUID, request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                   session: Session | None = Depends(registration_session),
                   binding: RuntimeStorageBinding = Depends(runtime_binding)):
    if saved_source(uid, request, session):
        return registrations().candidate_summary(uid, request, actor)
    if session is None:
        raise HTTPException(404, "DataSource not found.")
    return data_source_summary(find_source(session, uid, actor), actor, binding)
