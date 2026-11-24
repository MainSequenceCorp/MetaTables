"""Process-selected hosted or loopback development runtime."""

from __future__ import annotations

import errno
import ipaddress
import logging
import os
import socket
from dataclasses import dataclass, field, replace
from hmac import compare_digest
from pathlib import Path
from time import monotonic
from typing import Mapping
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException, Request
from mainsequence.server.caller_assertions import ASSERTION_HEADER

from metatables.api.app.platform_cache import (
    CALLER_IDENTITY_SECONDS,
    GRANT_TEAMS_SECONDS,
    PLATFORM_FACTS_TTL_SECONDS,
    PlatformCache,
)
from metatables.api.backend.integrations.catalog_data_sources import CatalogDataSourceProvider
from metatables.api.backend.integrations.credential_store import (
    CredentialStore,
    SDKCredentialStore,
    UnavailableCredentialStore,
)
from metatables.api.backend.integrations.data_source_provider import (
    DataSourceProvider,
)
from metatables.api.backend.integrations.local_workspace import (
    LocalWorkspace,
    select_local_workspace,
)
from metatables.api.backend.integrations.run_logs import LogSnapshots
from metatables.api.backend.integrations.runtime_binding import (
    RuntimeBindingError,
    RuntimeStorageBinding,
)
from metatables.contracts.runtime import HostedAgent, HostedEnvironment

logger = logging.getLogger(__name__)

LOCAL_TOKEN_HEADER = "X-MetaTables-Local-Token"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass(frozen=True)
class LocalIdentity:
    user_uid: UUID
    workspace: LocalWorkspace | None = None
    actor_facts: tuple[frozenset[UUID], bool] | None = field(default=None, repr=False)
    facts_expires_at: float = 0


@dataclass(frozen=True)
class RuntimeConfig:
    local_mode: bool
    bind_host: str = ""
    bind_port: int = 0
    listener_fd: int = -1
    local_token: str = field(default="", repr=False)
    allowed_origins: frozenset[str] = frozenset()
    developer_mode: bool = False
    configuration_path: Path | None = None

    @classmethod
    def from_environment(cls, env: Mapping[str, str] | None = None, *, local_mode: bool = False,
                         developer_mode: bool = False, configuration_path: Path | None = None) -> RuntimeConfig:
        from metatables.api.app.configuration import DeploymentConfiguration

        values = os.environ if env is None else env
        # Legacy environment switches deliberately have no authority. Mode is an
        # explicit entrypoint argument, gated by the deployment's YAML capability.
        if not (local_mode or developer_mode):
            return cls(local_mode=False, configuration_path=configuration_path)
        DeploymentConfiguration.load(configuration_path).require_development()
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
            local_mode=local_mode,
            bind_host=host,
            bind_port=port,
            listener_fd=listener_fd,
            local_token=token,
            allowed_origins=origins,
            developer_mode=developer_mode,
            configuration_path=configuration_path,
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


def resolve_sdk_user_identity() -> LocalIdentity:
    """Authenticate once using the developer's SDK session, not request headers."""
    from mainsequence.client.exceptions import ApiError
    from mainsequence.client.models_user import User
    from pydantic import ValidationError

    try:
        user = User.get_authenticated_user_details()
    except ApiError as exc:
        status = f"HTTP {exc.status_code}" if exc.status_code is not None else type(exc).__name__
        raise RuntimeError(f"Local SDK user lookup failed ({status}) at /api/v1/users/me/.") from exc
    except ValidationError as exc:
        fields = ", ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['type']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise RuntimeError(f"Local SDK user response failed validation at /api/v1/users/me/: {fields}.") from exc
    except Exception as exc:
        raise RuntimeError(f"Local SDK user lookup failed ({type(exc).__name__}) at /api/v1/users/me/.") from exc
    if type(getattr(user, "is_active", None)) is not bool or not user.is_active:
        raise RuntimeError("Local SDK User is inactive or has no active status")
    user_uid = _canonical_uuid(getattr(user, "uid", None), "User UID")
    from metatables.api.app.auth.boundary import missing_platform_facts, platform_facts
    # The SDK User model also parses workload Users, so it leaves these facts optional.
    if missing := missing_platform_facts(user):
        fields = ", ".join(f"{name}: missing" for name in missing)
        raise RuntimeError(f"Local SDK user response failed validation at /api/v1/users/me/: {fields}.")
    return LocalIdentity(user_uid=user_uid, actor_facts=platform_facts(user),
                         facts_expires_at=monotonic() + PLATFORM_FACTS_TTL_SECONDS)


def resolve_sdk_identity() -> LocalIdentity:
    from mainsequence.code_repository_context import get_git_source_context

    identity = resolve_sdk_user_identity()
    try:
        source = get_git_source_context()
    except Exception as exc:
        raise RuntimeError(f"Local SDK Git context is unavailable ({type(exc).__name__}).") from exc
    workspace = select_local_workspace(source=source)
    return replace(identity, workspace=workspace)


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
    log_snapshots: LogSnapshots = field(default_factory=LogSnapshots, repr=False, compare=False)
    identity: LocalIdentity | None = None
    data_sources: DataSourceProvider | None = None
    credential_store: CredentialStore = field(default_factory=UnavailableCredentialStore, repr=False, compare=False)
    binding: RuntimeStorageBinding = field(default_factory=RuntimeStorageBinding)
    bootstrap: object | None = None
    actor_facts_cache: PlatformCache[UUID, tuple[frozenset[UUID], bool]] = field(
        default_factory=PlatformCache, repr=False, compare=False)
    environment_cache: PlatformCache[UUID, HostedEnvironment] = field(
        default_factory=PlatformCache, repr=False, compare=False)
    agent_cache: PlatformCache[UUID, HostedAgent] = field(
        default_factory=PlatformCache, repr=False, compare=False)
    # Whether a hosted caller is a workload, and its branch (ADR 0029): fixed per User.
    caller_identity_cache: PlatformCache[UUID, tuple[bool, UUID | None]] = field(
        default_factory=lambda: PlatformCache(ttl=CALLER_IDENTITY_SECONDS, max_entries=4096),
        repr=False, compare=False)
    # The branches this catalog's grants name, keyed by the local grant generation.
    grant_branches: PlatformCache[int, frozenset[str]] = field(
        default_factory=lambda: PlatformCache(ttl=GRANT_TEAMS_SECONDS), repr=False, compare=False)
    # The teams this catalog's grants name, keyed by the local grant generation.
    grant_teams: PlatformCache[int, frozenset[str]] = field(
        default_factory=lambda: PlatformCache(ttl=GRANT_TEAMS_SECONDS), repr=False, compare=False)

    @property
    def workspace(self) -> LocalWorkspace | None:
        return self.identity.workspace if self.identity is not None else None


def initialize_runtime(config: RuntimeConfig) -> RuntimeState:
    from metatables.api.app.bootstrap import RuntimeBootstrap
    from metatables.api.app.configuration import DeploymentConfiguration
    deployment = DeploymentConfiguration.load(config.configuration_path)
    from metatables.api.backend.backends import connection_pool
    # Before the catalog engine opens: its pool and every server's cap are T (ADR 0022).
    connection_pool.configure(deployment.serving.concurrency)
    identity = None
    if config.local_mode or config.developer_mode:
        deployment.require_development()
        validate_local_listener(config)
        identity = resolve_sdk_identity() if config.local_mode else resolve_sdk_user_identity()
    bootstrap = RuntimeBootstrap(config, identity)
    if config.local_mode:
        from metatables.api.backend.integrations.credential_keys import key_provider
        from metatables.api.backend.integrations.local_credentials import LocalCredentialStore
        keys = key_provider(deployment.local_credentials, bootstrap.saved_path.parent.parent)
        credentials = LocalCredentialStore(keys, lambda: bootstrap.factory)
    else:
        credentials = SDKCredentialStore()
    bootstrap.credential_store = credentials
    # Hosted: the deployment's declared database, whose URI Secret wraps the store.
    candidate = bootstrap.initial_candidate()
    if candidate:
        try:
            bootstrap.configure(candidate, None)
        except Exception:
            logger.exception("Saved or declared runtime configuration is invalid")
            bootstrap.status = "unavailable"
            bootstrap.error = ("Saved runtime configuration is invalid. Configure the DataSource again in Settings."
                               if config.local_mode else "The declared runtime database configuration is invalid. "
                               "Fix runtime_database in the API's configuration.yaml, then deploy the API.")
    if not (config.local_mode or config.developer_mode) and bootstrap.status == "unavailable":
        # A hosted pod cannot repair its database through Settings. Fail startup
        # so it never advertises readiness with a permanently failed bootstrap;
        # the deployment's restart policy retries transient platform failures.
        bootstrap.close()
        raise RuntimeError(bootstrap.error or "The declared runtime database is unavailable.")
    state = RuntimeState(config=config, identity=identity, bootstrap=bootstrap, credential_store=bootstrap.credential_store)
    if identity is not None and identity.actor_facts is not None:
        state.actor_facts_cache.seed(identity.user_uid, identity.actor_facts,
                                    expires_at=identity.facts_expires_at)
    return state


def data_source_provider(state: RuntimeState) -> DataSourceProvider:
    if state.data_sources is not None:
        return state.data_sources
    # Explicit fixture bindings can provide a catalog without the runtime launcher.
    if state.bootstrap is None and state.binding.catalog_url:
        from metatables.api.app.auth.local_actor import _session_factory
        return CatalogDataSourceProvider(_session_factory(state.binding.catalog_url), state.credential_store, binding=state.binding)
    raise RuntimeBindingError("runtime_not_initialized")


def check_local_request(request: Request, state: RuntimeState) -> None:
    config = state.config
    if not (config.local_mode or config.developer_mode):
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
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(status_code=403, detail="Cross-site requests are rejected.")
    if request.method in UNSAFE_METHODS:
        origins = request.headers.getlist("origin")
        browser_request = any(name.lower().startswith("sec-fetch-") for name in request.headers)
        if not origins and not browser_request:
            return  # Native library clients are admitted by the private token.
        if len(origins) != 1 or origins[0] not in config.allowed_origins:
            raise HTTPException(status_code=403, detail="Local API Origin is invalid.")
