"""Mode-independent DataSource lookup and API-owned workspace source provider."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from api.backend.integrations.runtime_data_sources import (
    DataSourceIntegrationError,
    DataSourceMetadata,
    RuntimeDataSource,
)


class DataSourceProvider(Protocol):
    def get(
        self, uid: UUID, *, organization_uid: UUID, environment_uid: UUID
    ) -> RuntimeDataSource: ...

    def metadata(self, uid: UUID, *, organization_uid: UUID, environment_uid: UUID): ...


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

    def get(
        self, uid: UUID, *, organization_uid: UUID, environment_uid: UUID
    ) -> RuntimeDataSource:
        source = self.sources.get(uid)
        if source is None:
            raise DataSourceIntegrationError("data_source_not_available")
        if source.organization_uid != organization_uid or source.environment_uid != environment_uid:
            raise DataSourceIntegrationError("local_data_source_scope_mismatch")
        return source
