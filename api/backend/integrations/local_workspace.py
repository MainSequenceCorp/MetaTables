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
from sqlalchemy.engine import URL

from api.backend.domain.data_source_rules import CAPABILITIES, DataSourceCapabilities
from api.backend.integrations.runtime_data_sources import (
    RuntimeDataSource,
    SQLiteConnectionSettings,
)


@dataclass(frozen=True)
class LocalWorkspace:
    uid: UUID
    source: GitCodeRepositorySourceContext
    database_path: Path

    @property
    def catalog_path(self) -> Path:
        return self.database_path

    @property
    def tables_path(self) -> Path:
        return self.database_path

    @property
    def catalog_url(self) -> str:
        return URL.create("sqlite", database=str(self.catalog_path)).render_as_string(
            hide_password=False
        )

    @property
    def data_source(self) -> RuntimeDataSource:
        return RuntimeDataSource(
            uid=uuid5(self.uid, "tables"),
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
            display_name=f"Local MetaTables ({self.source.repository_branch})",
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


def _read_marker(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise RuntimeError("Local storage binding marker is unreadable.") from exc


def bind_workspace_files(workspace: LocalWorkspace) -> None:
    """Explicit initialization binds the single runtime file to its Git workspace."""
    _bind_file(workspace.tables_path, workspace_uid=workspace.uid, purpose="runtime")


def local_store_files(workspace: LocalWorkspace) -> tuple[Path, ...]:
    """Validate the exact workspace-owned files an explicit local reset may delete.

    Include the former adjacent two-file layout, but never infer ownership from
    a filename alone. Scope markers must match before any file is removed.
    """
    target = workspace.database_path
    if target.resolve() != target:
        raise RuntimeError("The local database location changed; configure it again before destruction.")
    databases = {target: "runtime"}
    for name, purpose in (("catalog.sqlite", "catalog"), ("tables.sqlite", "tables")):
        databases.setdefault(target.parent / name, purpose)
    data_files, markers = [], []
    for database, purpose in databases.items():
        data = [database.with_name(database.name + suffix) for suffix in ("", "-wal", "-shm", "-journal")]
        metadata = [database.with_name(database.name + suffix)
                    for suffix in (".metatables-scope.json", ".metatables-binding.json")]
        if not any(path.exists() or path.is_symlink() for path in data + metadata):
            continue
        for path in data + metadata:
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise RuntimeError("Local destruction requires regular workspace files, without symlinks.")
        if _read_marker(metadata[0]) != {"workspace_uid": str(workspace.uid), "purpose": purpose}:
            raise RuntimeError("A local file is unmarked or belongs to another workspace; it cannot be destroyed from Settings.")
        data_files.extend(data)
        markers.extend(metadata)
    # Preserve ownership markers until all associated data files are removed,
    # so an interrupted deletion can be retried safely.
    return tuple(data_files + markers)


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
    if values.get("METATABLES_CATALOG_DATABASE_URL") or values.get("METATABLES_LOCAL_TABLES_FILE"):
        raise RuntimeError("Separate catalog/table overrides are retired. Configure the runtime DataSource in Settings.")
    path = directory / "metatables.sqlite"
    return LocalWorkspace(uid, source, path)
