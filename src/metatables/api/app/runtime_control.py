"""Request admission around runtime reconfiguration and migration connections."""

import json
import os
from hashlib import sha256
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from metatables.api.app.auth.boundary import trusted_actor_facts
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
    source = getattr(bootstrap, "uid", None)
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
    def __init__(self, directory: Path | None = None):
        # The local launcher's private directory; readiness is published there.
        self.directory = directory
        self.lock = Lock()
        self.active = 0
        self.draining = False
        self.migrations = {}

    def enter(self, request):
        with self.lock:
            if self.draining:
                raise HTTPException(503, "Runtime configuration is changing; retry when it finishes.")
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
                raise HTTPException(409, "Migration connections are still in use; close them before reconfiguring the runtime.")
            if self.draining or self.active > 1:
                raise HTTPException(409, "Other API requests are active; retry when they finish.")
            self.draining = True

    def cancel(self):
        with self.lock:
            self.draining = False

    def started(self):
        if self.directory is not None:
            write_state(self.directory / "ready.json", {})

    def hold_migration(self, user_uid, runtime):
        # The credential outlives its HTTP request. Hold admission until the
        # client closes the connection, even for already-active catalog tables.
        with self.lock:
            if self.draining:
                raise HTTPException(503, "Runtime configuration is changing.")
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


@router.post("/runtime-migrations/{lease_uid}/release/")
def release_migration(lease_uid: UUID, request: Request, actor=Depends(trusted_actor_facts)):
    control = getattr(request.app.state, "runtime_control", None)
    if control is None:
        raise HTTPException(403, "Runtime control is unavailable.")
    control.release_migration(lease_uid, actor.user_uid)
    return {"ok": True}
