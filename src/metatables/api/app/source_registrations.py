"""Internal DataSource persistence before a catalog is available.

This storage backs /data-sources/; it is not a separate application resource.
The existing filename preserves previously saved registrations.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import HTTPException, Request, Response
from pydantic import ValidationError

from metatables.api.app.routes.data_sources import (
    SourceCreate,
    SourcePatch,
    credential_fields,
    payload,
    request_credentials,
)
from metatables.api.app.runtime_control import write_state
from metatables.api.app.source_passwords import password_configuration
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.catalog_data_sources import (
    parse_configuration,
    resolve_source,
)
from metatables.api.backend.integrations.credential_store import CredentialStoreError
from metatables.api.backend.integrations.runtime_binding import RuntimeStorageBinding
from metatables.api.backend.integrations.source_validation import validate_connection
from metatables.api.backend.presentation.data_source_summary import data_source_summary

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


def remember(row, request):
    """Keep registrations selectable when switching away from their catalog."""
    path = registry_path(request)
    with registry_lock:
        rows = read_registry(path)
        rows[str(row.uid)] = dict(uid=str(row.uid), display_name=row.display_name,
            class_type=row.class_type, configuration=row.configuration,
            storage_access_mode=row.storage_access_mode, status=row.status,
            is_default=False, created_at=row.created_at.isoformat())
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_state(path, rows)


def forget(uid, request):
    path = registry_path(request)
    with registry_lock:
        rows = read_registry(path)
        if rows.pop(str(uid), None) is not None:
            write_state(path, rows)


def reconcile_runtime(bootstrap, row, *, persist=True):
    """Repair IDs from the previous candidate-to-catalog registration flow."""
    if bootstrap.workspace is not None:
        return
    path = bootstrap.saved_path.with_name("runtime-source-candidates.json")
    previous_uid = bootstrap.selected_source_uid
    with registry_lock:
        rows = read_registry(path)
        previous = rows.get(previous_uid)
        if previous and previous_uid != str(row.uid):
            if previous["class_type"] != row.class_type or previous["configuration"] != row.configuration:
                raise HTTPException(409, "Saved runtime DataSource does not match its catalog registration.")
            del rows[previous_uid]
        rows[str(row.uid)] = dict(uid=str(row.uid), display_name=row.display_name,
            class_type=row.class_type, configuration=row.configuration,
            storage_access_mode=row.storage_access_mode, status=row.status,
            is_default=False, created_at=row.created_at.isoformat())
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_state(path, rows)
    bootstrap.selected_source_uid = str(row.uid)
    if persist or previous_uid != str(row.uid):
        bootstrap.persist_selection()


def get_row(path: Path, uid: UUID) -> dict:
    row = read_registry(path).get(str(uid))
    if row is None:
        raise HTTPException(404, "DataSource not found.")
    return row


def as_model(row: dict):
    return SimpleNamespace(**(row | {"uid": UUID(row["uid"]), "created_at": datetime.fromisoformat(row["created_at"])}))


def view(row: dict, caller: TrustedActorFacts, request: Request):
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


def create_candidate(body: SourceCreate, request: Request, caller: TrustedActorFacts):
    if body.is_default:
        raise HTTPException(409, "Choose the runtime DataSource in Settings.")
    row = body.model_dump(mode="json", exclude={"is_default"})
    row.update(uid=str(uuid4()), created_at=datetime.now(timezone.utc).isoformat(), status="REGISTERED", is_default=False)
    path = registry_path(request)
    with registry_lock:
        rows = read_registry(path)
        with password_configuration(row["configuration"], body.password, request_credentials(request), tls=credential_fields(body)) as prepared:
            row["configuration"] = prepared.values
            rows[row["uid"]] = row
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_state(path, rows)
            prepared.mark_saved()
    return view(row, caller, request)


def retrieve_candidate(uid: UUID, request: Request, caller: TrustedActorFacts):
    return view(get_row(registry_path(request), uid), caller, request)


def candidate_summary(uid: UUID, request: Request, caller: TrustedActorFacts):
    return data_source_summary(as_model(get_row(registry_path(request), uid)), caller, RuntimeStorageBinding())


def update_candidate(uid: UUID, body: SourcePatch, request: Request,
                     caller: TrustedActorFacts):
    if body.is_default:
        raise HTTPException(409, "Choose the runtime DataSource in Settings.")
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
        if row["class_type"] == "mssql" and any(credential_fields(body).values()):
            raise HTTPException(422, "SQL Server uses its configured driver certificate validation.")
        with password_configuration(values.get("configuration", row["configuration"]), body.password, request_credentials(request), tls=credential_fields(body)) as prepared:
            if body.password is not None or any(credential_fields(body).values()):
                values["configuration"] = prepared.values
            row.update(values, status="REGISTERED")
            write_state(path, rows)
            prepared.mark_saved()
        return view(row, caller, request)


def delete_candidate(uid: UUID, request: Request, caller: TrustedActorFacts):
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


def validate_candidate(uid: UUID, request: Request, caller: TrustedActorFacts):
    path = registry_path(request)
    with registry_lock:
        rows = read_registry(path)
        row = rows.get(str(uid))
        if row is None:
            raise HTTPException(404, "DataSource not found.")
        if row["storage_access_mode"] == "disabled":
            raise HTTPException(409, "Enable the DataSource before validating it.")
        try:
            validate_connection(resolve_source(as_model(row), request_credentials(request), binding=RuntimeStorageBinding()))
        except CredentialStoreError as exc:
            raise HTTPException(503, exc.message) from None
        except Exception:
            row["status"] = "FAILED"
            write_state(path, rows)
            raise HTTPException(503, "DataSource validation failed; check connection configuration and Secret access.") from None
        row["status"] = "AVAILABLE"
        write_state(path, rows)
        return view(row, caller, request)
