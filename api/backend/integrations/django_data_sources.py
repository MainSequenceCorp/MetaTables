"""Django-owned DataSource material for the MetaTables server.

Only the release workload credential is sent to this service operation. The
requesting User's MetaTable permission must already have been checked locally.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx

from api.backend.domain.data_source_rules import CAPABILITIES, DataSourceCapabilities


class DataSourceIntegrationError(RuntimeError):
    """A safe error that never includes database or workload credentials."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, repr=False)
class ConnectionSettings:
    host: str
    port: int
    database_name: str
    database_user: str
    password: str | None
    ssl_mode: str
    default_schema: str
    default_charset: str | None
    connection_timezone: str | None
    tls_ca_certificate: str | None
    tls_client_certificate: str | None
    tls_client_key: str | None


@dataclass(frozen=True, repr=False)
class RuntimeDataSource:
    uid: UUID
    organization_uid: UUID
    environment_uid: UUID
    class_type: str
    status: str
    capabilities: DataSourceCapabilities
    connection: ConnectionSettings


def _nonempty_string(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DataSourceIntegrationError("invalid_django_data_source_response")
    return value


def _optional_string(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise DataSourceIntegrationError("invalid_django_data_source_response")


def _uuid(value: Any) -> UUID:
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise DataSourceIntegrationError("invalid_django_data_source_response") from exc


def parse_runtime_data_source(
    payload: Any,
    *,
    expected_uid: UUID,
    expected_organization_uid: UUID,
    expected_environment_uid: UUID,
) -> RuntimeDataSource:
    """Validate a single source and its trusted release/Organization scope."""

    if not isinstance(payload, dict):
        raise DataSourceIntegrationError("invalid_django_data_source_response")
    connection = payload.get("connection")
    capability_values = payload.get("capabilities")
    if not isinstance(connection, dict) or not isinstance(capability_values, dict):
        raise DataSourceIntegrationError("invalid_django_data_source_response")
    uid = _uuid(payload.get("data_source_uid"))
    organization_uid = _uuid(payload.get("organization_uid"))
    environment_uid = _uuid(payload.get("organization_environment_uid"))
    if (
        uid != expected_uid
        or organization_uid != expected_organization_uid
        or environment_uid != expected_environment_uid
    ):
        raise DataSourceIntegrationError("django_data_source_scope_mismatch")
    if set(capability_values) != CAPABILITIES or any(
        type(value) is not bool for value in capability_values.values()
    ):
        raise DataSourceIntegrationError("invalid_django_data_source_response")
    port = connection.get("port")
    if type(port) is not int or port < 1 or port > 65535:
        raise DataSourceIntegrationError("invalid_django_data_source_response")
    settings = ConnectionSettings(
        host=_nonempty_string(connection.get("host")),
        port=port,
        database_name=_nonempty_string(connection.get("database_name")),
        database_user=_nonempty_string(connection.get("database_user")),
        password=_optional_string(connection.get("password")),
        ssl_mode=_nonempty_string(connection.get("ssl_mode")),
        default_schema=_nonempty_string(connection.get("default_schema")),
        default_charset=_optional_string(connection.get("default_charset")),
        connection_timezone=_optional_string(connection.get("connection_timezone")),
        tls_ca_certificate=_optional_string(connection.get("tls_ca_certificate")),
        tls_client_certificate=_optional_string(connection.get("tls_client_certificate")),
        tls_client_key=_optional_string(connection.get("tls_client_key")),
    )
    try:
        capabilities = DataSourceCapabilities(
            uid=uid,
            organization_uid=organization_uid,
            storage_access_mode=_nonempty_string(payload.get("storage_access_mode")),
            default_schema=settings.default_schema,
            enabled_capabilities=frozenset(
                name for name, enabled in capability_values.items() if enabled
            ),
        )
    except ValueError as exc:
        raise DataSourceIntegrationError("invalid_django_data_source_response") from exc
    return RuntimeDataSource(
        uid=uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        class_type=_nonempty_string(payload.get("class_type")),
        status=_nonempty_string(payload.get("status")),
        capabilities=capabilities,
        connection=settings,
    )


class DjangoDataSourceClient:
    """Exchange the release bootstrap secret and fetch current granted material.

    JWTs are cached until shortly before expiry. DataSource material is fetched
    anew for each call so a revoked release grant takes effect on the next call.
    """

    def __init__(
        self,
        *,
        backend_url: str,
        credential_id: str,
        credential_secret: str,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not backend_url or not credential_id or not credential_secret:
            raise DataSourceIntegrationError("runtime_credential_not_configured")
        self._backend_url = backend_url.rstrip("/")
        self._credential_id = credential_id
        self._credential_secret = credential_secret
        self._http = http_client or httpx.Client(timeout=5.0, follow_redirects=False)
        self._owns_http = http_client is None
        self._token: str | None = None
        self._token_valid_until = 0.0
        self._lock = threading.RLock()

    @classmethod
    def from_environment(cls, *, http_client: httpx.Client | None = None) -> DjangoDataSourceClient:
        if (os.getenv("MAINSEQUENCE_AUTH_MODE") or "").strip() != "runtime_credential":
            raise DataSourceIntegrationError("runtime_credential_not_configured")
        return cls(
            backend_url=os.getenv("MAINSEQUENCE_ENDPOINT") or "https://api.main-sequence.app",
            credential_id=os.getenv("MAINSEQUENCE_RUNTIME_CREDENTIAL_ID") or "",
            credential_secret=os.getenv("MAINSEQUENCE_RUNTIME_CREDENTIAL_SECRET") or "",
            http_client=http_client,
        )

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> DjangoDataSourceClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _exchange_token(self, *, force: bool = False) -> str:
        with self._lock:
            if not force and self._token and time.monotonic() < self._token_valid_until:
                return self._token
            self._token = None
            self._token_valid_until = 0.0
            try:
                response = self._http.post(
                    f"{self._backend_url}/api/v1/runtime-credentials/token/",
                    json={
                        "credential_id": self._credential_id,
                        "credential_secret": self._credential_secret,
                    },
                )
            except httpx.RequestError as exc:
                raise DataSourceIntegrationError("django_unavailable") from exc
            if response.status_code != 200:
                code = (
                    "runtime_credential_rejected"
                    if response.status_code in (400, 401, 403)
                    else "django_unavailable"
                )
                raise DataSourceIntegrationError(code)
            try:
                body = response.json()
            except ValueError as exc:
                raise DataSourceIntegrationError("invalid_django_token_response") from exc
            if not isinstance(body, dict) or body.get("token_type") != "Bearer":
                raise DataSourceIntegrationError("invalid_django_token_response")
            token = body.get("access")
            ttl = body.get("expires_in")
            if not isinstance(token, str) or not token or type(ttl) is not int or ttl < 1:
                raise DataSourceIntegrationError("invalid_django_token_response")
            self._token = token
            self._token_valid_until = time.monotonic() + max(0, ttl - 30)
            return token

    def get(
        self,
        uid: UUID,
        *,
        organization_uid: UUID,
        environment_uid: UUID,
    ) -> RuntimeDataSource:
        """Fetch the current snapshot after the calling use case authorizes TS access."""

        requested_uid = _uuid(uid)
        for attempt in range(2):
            token = self._exchange_token(force=attempt > 0)
            try:
                response = self._http.get(
                    f"{self._backend_url}/api/v1/data-sources/{requested_uid}/runtime-connection/",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
            except httpx.RequestError as exc:
                raise DataSourceIntegrationError("django_unavailable") from exc
            if response.status_code == 401 and attempt == 0:
                continue
            break
        if response.status_code == 404:
            raise DataSourceIntegrationError("data_source_not_available")
        if response.status_code == 403:
            raise DataSourceIntegrationError("data_source_runtime_access_denied")
        if response.status_code == 401:
            raise DataSourceIntegrationError("runtime_credential_rejected")
        if response.status_code != 200:
            raise DataSourceIntegrationError("django_unavailable")
        try:
            body = response.json()
        except ValueError as exc:
            raise DataSourceIntegrationError("invalid_django_data_source_response") from exc
        return parse_runtime_data_source(
            body,
            expected_uid=requested_uid,
            expected_organization_uid=organization_uid,
            expected_environment_uid=environment_uid,
        )
