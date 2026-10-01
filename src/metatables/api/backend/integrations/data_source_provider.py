"""Mode-independent DataSource lookup and API-owned workspace source provider."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import UUID

from metatables.api.backend.integrations.runtime_data_sources import (
    DataSourceIntegrationError,
    DataSourceMetadata,
    RuntimeDataSource,
)

SourcePurpose = Literal["runtime", "relation_read", "relation_inspection"]


class DataSourceProvider(Protocol):
    def get(self, uid: UUID, *, purpose: SourcePurpose = "runtime") -> RuntimeDataSource: ...

    def metadata(self, uid: UUID): ...


@dataclass(frozen=True)
class LocalDataSourceClient:
    sources: Mapping[UUID, RuntimeDataSource] = field(repr=False)

    def metadata(self, uid: UUID):
        source = self.sources.get(uid)
        if source is None:
            return None
        return DataSourceMetadata(
            uid=uid,
            class_type=source.class_type,
            status=source.status,
            storage_access_mode=source.storage_access_mode,
            display_name=source.display_name,
            default_schema=source.connection.default_schema,
        )

    def get(self, uid: UUID, *, purpose: SourcePurpose = "runtime") -> RuntimeDataSource:
        source = self.sources.get(uid)
        if source is None:
            raise DataSourceIntegrationError("data_source_not_available")
        return source
