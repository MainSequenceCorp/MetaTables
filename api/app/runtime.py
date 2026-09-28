"""Process-selected hosted or loopback development runtime."""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import socket
from dataclasses import dataclass, field
from functools import lru_cache
from hmac import compare_digest
from typing import Mapping
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException, Request
from mainsequence.server.caller_assertions import ASSERTION_HEADER

from api.backend.integrations.data_source_provider import (
    DataSourceProvider,
)
from api.backend.integrations.local_workspace import LocalWorkspace, select_local_workspace
from api.backend.integrations.catalog_data_sources import CatalogDataSourceProvider

LOCAL_TOKEN_HEADER = "X-MetaTables-Local-Token"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass(frozen=True)
class LocalIdentity:
    user_uid: UUID
    workspace: LocalWorkspace | None = None


@dataclass(frozen=True)
class RuntimeConfig:
    local_mode: bool
    bind_host: str = ""
    bind_port: int = 0
    listener_fd: int = -1
    local_token: str = field(default="", repr=False)
    allowed_origins: frozenset[str] = frozenset()

    @classmethod
    def from_environment(cls, env: Mapping[str, str] | None = None) -> RuntimeConfig:
        values = os.environ if env is None else env
        raw_mode = values.get("METATABLES_LOCAL_RUNTIME")
        if raw_mode not in (None, "true", "false"):
            raise RuntimeError("METATABLES_LOCAL_RUNTIME must be true or false")
        local_mode = raw_mode == "true"
        if not local_mode:
            return cls(local_mode=False)
        if values.get("MAINSEQUENCE_AUTH_MODE", "").strip() == "runtime_credential":
            raise RuntimeError("Hosted runtime credentials cannot enable local mode")
        host = values.get("METATABLES_LOCAL_BIND_HOST", "")
        try:
            address = ipaddress.ip_address(host)
            port = int(values.get("METATABLES_LOCAL_BIND_PORT", ""))
            listener_fd = int(values.get("METATABLES_LOCAL_LISTENER_FD", ""))
        except ValueError as exc:
            raise RuntimeError("Local API listener configuration is required") from exc
        if not address.is_loopback or not 1 <= port <= 65535 or listener_fd < 3:
            raise RuntimeError("Local API must use a loopback listener and valid port")
        token = values.get("METATABLES_LOCAL_TOKEN", "")
        if len(token) < 40 or not token.isascii():
            raise RuntimeError("The local launcher must supply a process token")
        origins = frozenset(
            value.strip() for value in values.get("METATABLES_LOCAL_ALLOWED_ORIGINS", "").split(",")
            if value.strip()
        )
        for origin in origins:
            try:
                url = urlsplit(origin)
                loopback = url.hostname == "localhost" or ipaddress.ip_address(url.hostname).is_loopback
                valid = (
                    url.scheme in {"http", "https"} and loopback and url.port
                    and not (url.username or url.password or url.path or url.query or url.fragment)
                )
            except (ValueError, TypeError):
                valid = False
            if not valid:
                raise RuntimeError("Local allowed origins must be exact loopback HTTP origins with ports")
        return cls(
            local_mode=True,
            bind_host=host,
            bind_port=port,
            listener_fd=listener_fd,
            local_token=token,
            allowed_origins=origins,
        )

    @property
    def profile(self) -> str:
        return "local" if self.local_mode else "hosted"

    @property
    def expected_host(self) -> str:
        host = f"[{self.bind_host}]" if ":" in self.bind_host else self.bind_host
        return f"{host}:{self.bind_port}"


def _canonical_uuid(value: object, field: str) -> UUID:
    if not isinstance(value, str):
        raise RuntimeError(f"SDK {field} is missing")
    try:
        result = UUID(value)
    except ValueError as exc:
        raise RuntimeError(f"SDK {field} is invalid") from exc
    if str(result) != value:
        raise RuntimeError(f"SDK {field} is not canonical")
    return result


def resolve_sdk_identity() -> LocalIdentity:
    """Authenticate once using the developer's SDK session, not request headers."""
    from mainsequence.client.models_user import User
    from mainsequence.code_repository_context import get_git_source_context

    try:
        user = User.get_authenticated_user_details()
        source = get_git_source_context()
    except Exception as exc:
        raise RuntimeError("Local SDK identity is unavailable") from exc
    if type(getattr(user, "is_active", None)) is not bool or not user.is_active:
        raise RuntimeError("Local SDK User is inactive or has no active status")
    user_uid = _canonical_uuid(getattr(user, "uid", None), "User UID")
    workspace = select_local_workspace(source=source)
    return LocalIdentity(
        user_uid=user_uid,
        workspace=workspace,
    )


def validate_local_listener(config: RuntimeConfig) -> None:
    """Check the inherited listening socket before resolving any SDK identity."""
    try:
        with socket.socket(fileno=os.dup(config.listener_fd)) as listener:
            address = listener.getsockname()
            try:
                listening = listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
            except OSError as exc:
                if exc.errno != errno.ENOPROTOOPT:
                    raise
                # Some macOS sockets do not expose SO_ACCEPTCONN. The local
                # launcher creates and listens on the inherited socket.
                listening = True
            if (
                listener.family not in {socket.AF_INET, socket.AF_INET6}
                or listener.type & socket.SOCK_STREAM != socket.SOCK_STREAM
                or not isinstance(address, tuple)
                or len(address) < 2
                or not listening
            ):
                raise RuntimeError("Local API inherited socket is not listening")
            if address[0] != config.bind_host or address[1] != config.bind_port:
                raise RuntimeError("Local API listener does not match loopback configuration")
    except OSError as exc:
        raise RuntimeError("Local API inherited listener is unavailable") from exc


@dataclass(frozen=True)
class RuntimeState:
    config: RuntimeConfig
    identity: LocalIdentity | None = None
    data_sources: DataSourceProvider | None = None

    @property
    def workspace(self) -> LocalWorkspace | None:
        return self.identity.workspace if self.identity is not None else None


def initialize_runtime(config: RuntimeConfig) -> RuntimeState:
    if not config.local_mode:
        return RuntimeState(config=config)
    validate_local_listener(config)
    identity = resolve_sdk_identity()
    if identity.workspace is None:
        raise RuntimeError("Local API requires an SDK Git workspace binding.")
    from api.backend.persistence.database import create_catalog_engine, upgrade_catalog

    engine = create_catalog_engine(identity.workspace.catalog_url, allow_sqlite=True)
    upgrade_catalog(engine)
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy import select
    from api.backend.persistence.models import DataSource
    from api.backend.persistence.locking import lock_catalog
    factory = sessionmaker(engine, expire_on_commit=False)
    source = identity.workspace.data_source
    with factory() as session:
        lock_catalog(session)
        if session.get(DataSource, source.uid) is None:
            has_default = session.scalar(select(DataSource.uid).where(DataSource.is_default.is_(True)))
            session.add(DataSource(uid=source.uid, created_by_user_uid=identity.user_uid,
                display_name=source.display_name, class_type="sqlite", status="AVAILABLE",
                storage_access_mode="read_write", is_default=has_default is None,
                configuration={"path": str(identity.workspace.tables_path)}))
            session.commit()
    # Registry reads must not acquire a second SQLite write lock while a table
    # request already owns the catalog transaction.
    from sqlalchemy import create_engine
    engine.dispose()
    reader = create_engine(identity.workspace.catalog_url,
                           connect_args={"check_same_thread": False, "timeout": 30})
    sources = CatalogDataSourceProvider(sessionmaker(reader, expire_on_commit=False))
    return RuntimeState(config=config, identity=identity, data_sources=sources)


@lru_cache(maxsize=1)
def _hosted_data_sources() -> CatalogDataSourceProvider:
    from api.app.auth.local_actor import catalog_session_factory
    return CatalogDataSourceProvider(catalog_session_factory())


def data_source_provider(state: RuntimeState) -> DataSourceProvider:
    if state.config.local_mode:
        assert state.data_sources is not None
        return state.data_sources
    return _hosted_data_sources()


def check_local_request(request: Request, state: RuntimeState) -> None:
    config = state.config
    if not config.local_mode:
        return
    client_host = request.client.host if request.client else ""
    try:
        if not ipaddress.ip_address(client_host).is_loopback:
            raise ValueError("non-loopback peer")
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Local API requires a loopback peer.") from exc
    hosts = request.headers.getlist("host")
    if len(hosts) != 1 or hosts[0] != config.expected_host:
        raise HTTPException(status_code=403, detail="Local API Host is invalid.")
    if ASSERTION_HEADER.lower() in request.headers:
        raise HTTPException(status_code=401, detail="Caller assertion is not accepted locally.")
    tokens = request.headers.getlist(LOCAL_TOKEN_HEADER)
    if len(tokens) != 1 or not tokens[0].isascii() or not compare_digest(tokens[0], config.local_token):
        raise HTTPException(status_code=401, detail="Local API token is required.")
    if state.workspace is not None:
        from mainsequence.code_repository_context import validate_git_source_context

        from api.backend.integrations.local_workspace import source_descriptor
        try:
            current = validate_git_source_context()
            if current != state.workspace.source:
                raise ValueError("API source changed")
        except Exception as exc:
            raise HTTPException(409, "Local API Git source changed; restart the API.") from exc
        # The API owns the browser's workspace. Native Python clients supply
        # their own Git facts to detect a client using another checkout.
        sources = request.headers.getlist("X-MetaTables-Git-Source")
        if sources:
            try:
                if len(sources) != 1 or json.loads(sources[0]) != source_descriptor(state.workspace.source):
                    raise ValueError("client source mismatch")
            except (ValueError, TypeError) as exc:
                raise HTTPException(409, "Local client Git source does not match the API workspace.") from exc
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(status_code=403, detail="Cross-site requests are rejected.")
    if request.method in UNSAFE_METHODS:
        origins = request.headers.getlist("origin")
        browser_request = any(name.lower().startswith("sec-fetch-") for name in request.headers)
        if not origins and not browser_request:
            return  # Native library clients are admitted by the private token.
        if len(origins) != 1 or origins[0] not in config.allowed_origins:
            raise HTTPException(status_code=403, detail="Local API Origin is invalid.")
