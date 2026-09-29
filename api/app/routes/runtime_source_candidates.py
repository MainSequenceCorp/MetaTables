"""Admin-owned database registrations available before runtime bootstrap."""

import json
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import ValidationError

from api.app.auth.boundary import AdmittedCaller, require_admin
from api.app.routes.data_sources import (
    SourceCreate,
    SourcePage,
    SourcePatch,
    SourceRecord,
    SourceRoute,
    payload,
)
from api.app.runtime_control import write_state
from api.backend.integrations.catalog_data_sources import parse_configuration, resolve_source
from api.backend.integrations.runtime_binding import RuntimeStorageBinding
from api.backend.integrations.source_validation import validate_connection
from api.backend.presentation.data_source_summary import DataSourceSummary, data_source_summary

router = APIRouter(prefix="/runtime-source-candidates", tags=["Runtime DataSources"], route_class=SourceRoute)
registry_lock = Lock()


def registry_path(request: Request) -> Path:
    bootstrap = request.app.state.runtime.bootstrap
    if bootstrap is None:
        raise HTTPException(503, "Runtime DataSource registry is unavailable.")
    return bootstrap.saved_path.with_name("runtime-source-candidates.json")


def read_registry(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text())
        if isinstance(value, dict) and all(isinstance(row, dict) for row in value.values()):
            return value
    except (OSError, ValueError):
        pass
    raise HTTPException(503, "Saved DataSource registrations cannot be read.")


def get_row(path: Path, uid: UUID) -> dict:
    row = read_registry(path).get(str(uid))
    if row is None:
        raise HTTPException(404, "DataSource not found.")
    return row


def as_model(row: dict):
    return SimpleNamespace(**(row | {"uid": UUID(row["uid"]), "created_at": datetime.fromisoformat(row["created_at"])}))


def view(row: dict, caller: AdmittedCaller, request: Request):
    result = payload(as_model(row), caller, RuntimeStorageBinding())
    if selected_uid(request) == row["uid"]:
        result["can_manage"] = False
    return result


def selected_uid(request: Request) -> str | None:
    path = request.app.state.runtime.bootstrap.saved_path
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text()).get("hosted_source_uid")
    except (OSError, ValueError):
        return None


@router.get("/", response_model=SourcePage)
def list_candidates(request: Request, caller: AdmittedCaller = Depends(require_admin), search: str = "",
                    limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    rows = sorted(read_registry(registry_path(request)).values(), key=lambda row: (row["display_name"].lower(), row["uid"]))
    if search.strip():
        rows = [row for row in rows if search.strip().lower() in row["display_name"].lower()]
    count = len(rows)
    return dict(count=count, results=[view(row, caller, request) for row in rows[offset:offset + limit]],
                next=str(request.url.include_query_params(offset=offset + limit, limit=limit)) if offset + limit < count else None,
                previous=str(request.url.include_query_params(offset=max(0, offset - limit), limit=limit)) if offset else None)


@router.post("/", response_model=SourceRecord, status_code=201)
def create_candidate(body: SourceCreate, request: Request, caller: AdmittedCaller = Depends(require_admin)):
    if body.is_default:
        raise HTTPException(422, "Choose the runtime DataSource in Settings.")
    row = body.model_dump(mode="json", exclude={"is_default"})
    row.update(uid=str(uuid4()), created_at=datetime.now(timezone.utc).isoformat(), status="REGISTERED", is_default=False)
    path = registry_path(request)
    with registry_lock:
        rows = read_registry(path)
        rows[row["uid"]] = row
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_state(path, rows)
    return view(row, caller, request)


@router.get("/{uid}/", response_model=SourceRecord)
def retrieve_candidate(uid: UUID, request: Request, caller: AdmittedCaller = Depends(require_admin)):
    return view(get_row(registry_path(request), uid), caller, request)


@router.get("/{uid}/summary/", response_model=DataSourceSummary)
def candidate_summary(uid: UUID, request: Request, caller: AdmittedCaller = Depends(require_admin)):
    return data_source_summary(as_model(get_row(registry_path(request), uid)), caller, RuntimeStorageBinding())


@router.patch("/{uid}/", response_model=SourceRecord)
def update_candidate(uid: UUID, body: SourcePatch, request: Request,
                     caller: AdmittedCaller = Depends(require_admin)):
    if body.is_default:
        raise HTTPException(422, "Choose the runtime DataSource in Settings.")
    path = registry_path(request)
    with registry_lock:
        rows = read_registry(path)
        row = rows.get(str(uid))
        if row is None:
            raise HTTPException(404, "DataSource not found.")
        if selected_uid(request) == str(uid):
            raise HTTPException(409, "Select another runtime DataSource before editing this one.")
        values = body.model_dump(mode="json", exclude_unset=True, exclude={"is_default"})
        if any(value is None for value in values.values()):
            raise HTTPException(422, "DataSource fields cannot be null.")
        if "configuration" in values:
            try:
                values["configuration"] = parse_configuration(row["class_type"], values["configuration"]).model_dump(mode="json")
            except ValidationError as exc:
                raise HTTPException(422, exc.errors(include_input=False, include_context=False)) from None
        row.update(values, status="REGISTERED")
        write_state(path, rows)
        return view(row, caller, request)


@router.delete("/{uid}/", status_code=204)
def delete_candidate(uid: UUID, request: Request, caller: AdmittedCaller = Depends(require_admin)):
    path = registry_path(request)
    with registry_lock:
        rows = read_registry(path)
        if str(uid) not in rows:
            raise HTTPException(404, "DataSource not found.")
        if selected_uid(request) == str(uid):
            raise HTTPException(409, "Select another runtime DataSource before removing this one.")
        del rows[str(uid)]
        write_state(path, rows)
    return Response(status_code=204)


@router.post("/{uid}/validate/", response_model=SourceRecord)
def validate_candidate(uid: UUID, request: Request, caller: AdmittedCaller = Depends(require_admin)):
    path = registry_path(request)
    with registry_lock:
        rows = read_registry(path)
        row = rows.get(str(uid))
        if row is None:
            raise HTTPException(404, "DataSource not found.")
        if row["storage_access_mode"] == "disabled":
            raise HTTPException(409, "Enable the DataSource before validating it.")
        try:
            validate_connection(resolve_source(as_model(row), binding=RuntimeStorageBinding()))
        except Exception:
            row["status"] = "FAILED"
            write_state(path, rows)
            raise HTTPException(503, "DataSource validation failed; check connection configuration and Secret access.") from None
        row["status"] = "AVAILABLE"
        write_state(path, rows)
        return view(row, caller, request)
