"""Admission and durable handoff for a supervised developer runtime transition."""

import json
import os
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from metatables.api.app.auth.boundary import require_admin, trusted_actor_facts
from metatables.api.app.configuration import DeploymentConfiguration
from metatables.api.backend.persistence.models import (
    MetaTable,
    PhysicalOperation,
    UpdateDetails,
    UpdateRun,
)


def write_state(path: Path, value: dict):
    temporary = path.with_name(f".{path.name}-{uuid4().hex}")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            os.chmod(temporary, 0o600)
            json.dump(value, stream)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)



def unfinished_work(session) -> bool:
    checks = (
        select(UpdateDetails.update_uid).where(UpdateDetails.active_update.__eq__(True)),
        select(UpdateRun.uid).where(UpdateRun.ended_at.is_(None)),
        select(PhysicalOperation.uid).where(PhysicalOperation.status.in_(
            ("planned", "running", "reconciliation_required"))),
        select(MetaTable.uid).where(MetaTable.schema_management_mode == "alembic_managed",
                                   MetaTable.provisioning_status == "reserved"),
    )
    return any(session.scalar(statement.limit(1)) is not None for statement in checks)


def runtime_instance_id(runtime) -> str:
    """Identify the runtime binding, never the process (MetaTables #14).

    Every process and pod serving the same mode, database, runtime DataSource
    and catalog revision reports the same ID, so a deploy or restart keeps open
    pages valid. It changes only when that binding changes.
    """
    bootstrap = getattr(runtime, "bootstrap", None)
    candidate = getattr(bootstrap, "candidate", None) or {}
    source = getattr(bootstrap, "uid", None) or getattr(bootstrap, "selected_source_uid", None)
    binding = {
        "mode": "local" if runtime.config.local_mode else "hosted",
        # Public configuration and Secret references only; never resolved credentials.
        "database": [candidate.get("class_type"), candidate.get("configuration")],
        "source": str(source) if source else None,
        "active": bool(getattr(bootstrap, "active", False)),
        "revisions": sorted(getattr(bootstrap, "current", None) or []),
    }
    return sha256(json.dumps(binding, sort_keys=True, default=str).encode()).hexdigest()[:32]


class RuntimeControl:
    def __init__(self, directory: Path, configuration: Path, shutdown, *, error=None):
        self.directory = directory
        self.configuration = configuration
        self.shutdown = shutdown
        self.error = error
        self.lock = Lock()
        self.active = 0
        self.draining = False
        self.migrations = {}

    def enter(self, request):
        with self.lock:
            if self.draining:
                raise HTTPException(503, "Runtime is restarting; wait for the selected mode.")
            supplied = request.headers.get("X-MetaTables-Runtime-Instance")
            if supplied and supplied != runtime_instance_id(request.app.state.runtime):
                raise HTTPException(409, "API runtime changed; reload its context before continuing.")
            self.active += 1

    def leave(self):
        with self.lock:
            self.active -= 1

    def begin(self):
        with self.lock:
            if self.migrations:
                raise HTTPException(409, "Migration connections are still in use; close them before switching.")
            if self.draining or self.active > 1:
                raise HTTPException(409, "Other API requests are active; retry when they finish.")
            self.draining = True

    def cancel(self):
        with self.lock:
            self.draining = False

    def started(self, mode):
        if self.directory is not None:
            write_state(self.directory / "ready.json", {"mode": mode})

    def hold_migration(self, user_uid, runtime):
        # The credential outlives its HTTP request. Hold admission until the
        # client closes the connection, even for already-active catalog tables.
        with self.lock:
            if self.draining:
                raise HTTPException(503, "Runtime is restarting.")
            uid = uuid4()
            self.migrations[uid] = user_uid
            return {"runtime_lease_uid": str(uid), "runtime_instance_id": runtime_instance_id(runtime)}

    def release_migration(self, uid, user_uid):
        with self.lock:
            owner = self.migrations.get(uid)
            if owner is not None and owner != user_uid:
                raise HTTPException(404, "Migration connection not found.")
            self.migrations.pop(uid, None)


router = APIRouter(tags=["Runtime"])


class RuntimeSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["local", "hosted"]


@router.post("/runtime-migrations/{lease_uid}/release/")
def release_migration(lease_uid: UUID, request: Request, actor=Depends(trusted_actor_facts)):
    control = getattr(request.app.state, "runtime_control", None)
    if control is None:
        raise HTTPException(403, "Runtime switching is available only in the developer launcher.")
    control.release_migration(lease_uid, actor.user_uid)
    return {"ok": True}


@router.post("/runtime-mode/", status_code=202)
def select_runtime(body: RuntimeSelection, request: Request, background: BackgroundTasks,
                   caller=Depends(require_admin)):
    # Only the loopback supervisor installs this controller. The existing private
    # transport guard runs before routing, for both local and hosted development.
    control = getattr(request.app.state, "runtime_control", None)
    if control is None or control.shutdown is None:
        raise HTTPException(403, "Runtime switching is available only in the developer launcher.")
    try:
        DeploymentConfiguration.load(control.configuration).require_development()
    except RuntimeError as exc:
        raise HTTPException(403, str(exc)) from None
    current = request.app.state.runtime.config.profile
    if body.mode == current:
        return {"mode": current, "restarting": False}
    control.begin()
    try:
        bootstrap = request.app.state.runtime.bootstrap
        if bootstrap is not None:
            if bootstrap.active:
                with bootstrap.factory() as session:
                    if unfinished_work(session):
                        raise HTTPException(409, "Finish updates, migrations and physical operations before switching.")
    except HTTPException:
        control.cancel()
        raise
    except Exception:
        control.cancel()
        raise HTTPException(409, "Unable to switch runtime mode. Check its current operations.") from None
    try:
        write_state(control.directory / "request.json", {"mode": body.mode})
    except OSError:
        control.cancel()
        raise HTTPException(503, "Unable to record the runtime switch; the current mode remains active.") from None
    background.add_task(control.shutdown)
    return {"mode": body.mode, "restarting": True}
