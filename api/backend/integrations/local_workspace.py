"""API-owned local storage binding using SDK identity and frozen Git facts."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from uuid import NAMESPACE_URL, UUID, uuid5

from mainsequence.code_repository_context import GitCodeRepositorySourceContext
from sqlalchemy.engine import URL, make_url

from api.backend.domain.data_source_rules import CAPABILITIES, DataSourceCapabilities
from api.backend.integrations.runtime_data_sources import (
    RuntimeDataSource,
    SQLiteConnectionSettings,
)


@dataclass(frozen=True)
class LocalWorkspace:
    uid: UUID
    source: GitCodeRepositorySourceContext
    catalog_path: Path
    tables_path: Path

    @property
    def catalog_url(self) -> str:
        return URL.create("sqlite", database=str(self.catalog_path)).render_as_string(
            hide_password=False
        )

    @property
    def data_source(self) -> RuntimeDataSource:
        return RuntimeDataSource(
            uid=uuid5(self.uid, "tables"),
            environment_uid=self.uid,
            class_type="sqlite",
            status="AVAILABLE",
            capabilities=DataSourceCapabilities(
                uid=uuid5(self.uid, "tables"),
                storage_access_mode="read_write",
                default_schema="public",
                enabled_capabilities=CAPABILITIES
                - {
                    "supports_postgresql_connection",
                    "supports_timescale_extension",
                    "supports_hypertables",
                    "supports_compression_policy",
                    "supports_retention_policy",
                },
            ),
            connection=SQLiteConnectionSettings(path=self.tables_path),
            display_name=f"Local tables ({self.source.repository_branch})",
        )


def source_descriptor(source: GitCodeRepositorySourceContext) -> dict[str, str]:
    return {
        "repository_root": str(source.repository_root),
        "canonical_repository_identity": source.canonical_repository_identity,
        "repository_branch": source.repository_branch,
        "repository_ref": source.repository_ref,
        "commit_sha": source.commit_sha,
    }


def _file_path(value: str, *, directory: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = directory / path
    path = path.resolve()
    if path.name in {"", ".", "..", ":memory:"} or path.is_dir():
        raise RuntimeError("Local SQLite storage requires a persistent file.")
    return path


def _bind_file(path: Path, *, workspace_uid: UUID, purpose: str) -> None:
    """An explicit file override cannot silently join another branch's store."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = path.with_name(path.name + ".metatables-scope.json")
    payload = {"workspace_uid": str(workspace_uid), "purpose": purpose}
    # Publish a complete marker atomically; concurrent API startups never read
    # another process's partially written identity file.
    descriptor, temporary = tempfile.mkstemp(prefix=".metatables-scope-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
        try:
            os.link(temporary, marker)
        except FileExistsError:
            try:
                existing = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RuntimeError("Local storage scope marker is unreadable.") from exc
            if existing != payload:
                raise RuntimeError(
                    "Local SQLite file is already bound to a different workspace or purpose."
                )
    finally:
        Path(temporary).unlink(missing_ok=True)


def select_local_workspace(
    *,
    source: GitCodeRepositorySourceContext,
    values: Mapping[str, str] | None = None,
    bind_files: bool = True,
) -> LocalWorkspace:
    values = os.environ if values is None else values
    if values.get("METATABLES_DATA_SOURCE_UID"):
        raise RuntimeError(
            "Local mode cannot select a hosted DataSource UID; unset METATABLES_DATA_SOURCE_UID."
        )
    if values.get("LOCAL_DATA_SOURCES_FILE"):
        raise RuntimeError(
            "LOCAL_DATA_SOURCES_FILE is retired; configure API-owned SQLite storage instead."
        )
    identity = json.dumps(
        [
            str(source.repository_root.resolve()),
            source.canonical_repository_identity,
            source.repository_branch,
        ],
        separators=(",", ":"),
    )
    uid = uuid5(NAMESPACE_URL, "metatables:workspace:" + identity)
    root = (
        Path(values.get("METATABLES_LOCAL_STORAGE_DIR") or Path.home() / ".local/share/metatables")
        .expanduser()
        .resolve()
    )
    directory = root / str(uid)
    catalog_path = directory / "catalog.sqlite"
    inherited = values.get("METATABLES_CATALOG_DATABASE_URL")
    if inherited:
        url = make_url(inherited)
        if (
            url.get_backend_name() != "sqlite"
            or not url.database
            or not Path(url.database).is_absolute()
            or url.query
            or url.host
            or url.username
            or url.password
        ):
            raise RuntimeError(
                "Local mode requires an absolute SQLite catalog file; remove inherited database URLs."
            )
        catalog_path = _file_path(url.database, directory=directory)
    tables_path = _file_path(
        values.get("METATABLES_LOCAL_TABLES_FILE") or "tables.sqlite", directory=directory
    )
    if catalog_path == tables_path:
        raise RuntimeError("The catalog and application tables must use separate SQLite files.")
    if bind_files:
        if not catalog_path.exists() and not inherited:
            from api.backend.integrations.local_storage_adoption import matching_legacy_directories
            if matching_legacy_directories(root, source):
                raise RuntimeError(
                    "An earlier local store exists for this checkout and branch. Stop the API and "
                    "run 'metatables local-storage adopt LEGACY_DIRECTORY' before starting."
                )
        # Validate all paths before binding either file.
        for path, purpose in ((catalog_path, "catalog"), (tables_path, "tables")):
            _bind_file(path, workspace_uid=uid, purpose=purpose)
    return LocalWorkspace(uid, source, catalog_path, tables_path)
