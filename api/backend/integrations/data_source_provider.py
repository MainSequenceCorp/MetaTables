"""Mode-independent DataSource lookup and guarded local fixture provider."""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Protocol
from uuid import UUID

from api.backend.integrations.runtime_data_sources import (
    DataSourceIntegrationError,
    DataSourceMetadata,
    RuntimeDataSource,
    parse_runtime_data_source,
)


class DataSourceProvider(Protocol):
    def get(
        self, uid: UUID, *, organization_uid: UUID, environment_uid: UUID
    ) -> RuntimeDataSource: ...

    def metadata(self, uid: UUID, *, organization_uid: UUID, environment_uid: UUID): ...


def _uid(value: object) -> UUID:
    if not isinstance(value, str):
        raise RuntimeError("Local DataSource UID is missing")
    try:
        result = UUID(value)
    except ValueError as exc:
        raise RuntimeError("Local DataSource UID is invalid") from exc
    if str(result) != value:
        raise RuntimeError("Local DataSource UID is not canonical")
    return result


def _local_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class LocalDataSourceClient:
    sources: Mapping[UUID, RuntimeDataSource] = field(repr=False)

    def metadata(self, uid: UUID, *, organization_uid: UUID, environment_uid: UUID):
        source = self.sources.get(uid)
        if source is None or (source.organization_uid, source.environment_uid) != (
            organization_uid, environment_uid
        ):
            return None
        return DataSourceMetadata(
            uid=uid, class_type=source.class_type, status=source.status,
            storage_access_mode=source.capabilities.storage_access_mode,
            display_name=source.display_name, environment_name=source.environment_name,
        )

    @classmethod
    def from_file(cls, path: str | None) -> LocalDataSourceClient:
        if path is None:
            return cls(sources=MappingProxyType({}))
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise RuntimeError("Local DataSource file is unreadable or invalid") from exc
        if not isinstance(document, dict) or set(document) != {"data_sources"}:
            raise RuntimeError("Local DataSource file must contain data_sources only")
        entries = document["data_sources"]
        if not isinstance(entries, list):
            raise RuntimeError("Local data_sources must be a list")
        sources: dict[UUID, RuntimeDataSource] = {}
        for payload in entries:
            if not isinstance(payload, dict):
                raise RuntimeError("Local DataSource entry must be an object")
            try:
                uid = _uid(payload.get("data_source_uid"))
                organization_uid = _uid(payload.get("organization_uid"))
                environment_uid = _uid(payload.get("organization_environment_uid"))
                source = parse_runtime_data_source(
                    payload,
                    expected_uid=uid,
                    expected_organization_uid=organization_uid,
                    expected_environment_uid=environment_uid,
                )
            except DataSourceIntegrationError as exc:
                raise RuntimeError("Local DataSource entry is invalid") from exc
            if (
                uid in sources
                or source.status != "AVAILABLE"
                or source.class_type not in {"postgresql", "timescale_db"}
                or not _local_host(source.connection.host)
            ):
                raise RuntimeError("Local DataSource is unavailable, duplicated, or non-local")
            sources[uid] = source
        return cls(sources=MappingProxyType(sources))

    def get(
        self, uid: UUID, *, organization_uid: UUID, environment_uid: UUID
    ) -> RuntimeDataSource:
        source = self.sources.get(uid)
        if source is None:
            raise DataSourceIntegrationError("data_source_not_available")
        if source.organization_uid != organization_uid or source.environment_uid != environment_uid:
            raise DataSourceIntegrationError("local_data_source_scope_mismatch")
        return source
