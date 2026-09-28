"""Explicit, non-destructive adoption of local stores with an earlier identity."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import MetaData, Table, select, update

from api.backend.integrations.local_workspace import _bind_file, select_local_workspace
from api.backend.persistence.database import create_catalog_engine, upgrade_catalog


def matching_legacy_directories(root, source):
    """Recognize the retired directory layout using filesystem facts only."""
    if not root.is_dir():
        return ()
    matches = []
    for partition in root.iterdir():
        try:
            partition_uid = UUID(partition.name)
        except ValueError:
            continue
        identity = json.dumps(
            [
                str(partition_uid),
                str(source.repository_root.resolve()),
                source.canonical_repository_identity,
                source.repository_branch,
            ],
            separators=(",", ":"),
        )
        uid = uuid5(NAMESPACE_URL, "metatables:workspace:" + identity)
        candidate = partition / str(uid)
        if (candidate / "catalog.sqlite").exists() or (candidate / "tables.sqlite").exists():
            matches.append(candidate)
    return tuple(sorted(matches))


def adopt_local_storage(legacy_directory: Path, *, source, values=None):
    """Copy both stopped-API databases, migrate the copy, then publish it.

    Originals and their sidecars are never modified. The caller explicitly
    chooses the source; no platform membership or ownership is consulted.
    """
    values = os.environ if values is None else values
    if values.get("METATABLES_CATALOG_DATABASE_URL") or values.get("METATABLES_LOCAL_TABLES_FILE"):
        raise RuntimeError("Unset storage file overrides before adopting a local store")
    target = select_local_workspace(source=source, values=values, bind_files=False)
    destination = target.catalog_path.parent
    if destination.exists():
        raise RuntimeError(
            "Destination workspace already exists; adoption never overwrites a store"
        )
    legacy = legacy_directory.expanduser().resolve()
    old_uid = None
    for purpose in ("catalog", "tables"):
        path = legacy / f"{purpose}.sqlite"
        if not path.is_file():
            raise RuntimeError(f"Legacy {purpose}.sqlite is missing")
        try:
            marker = json.loads(path.with_name(path.name + ".metatables-scope.json").read_text())
            uid = UUID(marker["workspace_uid"])
            if marker["purpose"] != purpose or (old_uid is not None and old_uid != uid):
                raise ValueError("scope mismatch")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("Legacy storage markers must identify one workspace") from exc
        old_uid = uid
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = Path(tempfile.mkdtemp(prefix=".adopt-", dir=destination.parent))
    try:
        for purpose in ("catalog", "tables"):
            original = legacy / f"{purpose}.sqlite"
            copied = staging / original.name
            with sqlite3.connect(original.as_uri() + "?mode=ro", uri=True) as src:
                with sqlite3.connect(copied) as dst:
                    src.backup(dst)
            os.chmod(copied, 0o600)
        engine = create_catalog_engine(f"sqlite:///{staging / 'catalog.sqlite'}", allow_sqlite=True)
        try:
            upgrade_catalog(engine)
            with engine.begin() as connection:
                metadata = MetaData()
                metadata.reflect(bind=connection)
                old_source_uid, new_source_uid = uuid5(old_uid, "tables"), target.data_source.uid
                for table in metadata.sorted_tables:
                    for column, old, new in (
                        ("environment_uid", old_uid, target.uid),
                        ("data_source_uid", old_source_uid, new_source_uid),
                    ):
                        if column not in table.c:
                            continue
                        # Reflected SQLite UUID columns are CHAR(32).
                        existing = set(connection.scalars(select(table.c[column]).distinct()))
                        if existing - {old.hex}:
                            raise RuntimeError(
                                "Legacy catalog contains another scope or DataSource; adoption stopped"
                            )
                        connection.execute(
                            update(table)
                            .where(table.c[column] == old.hex)
                            .values({column: new.hex})
                        )
        finally:
            engine.dispose()
        for purpose in ("catalog", "tables"):
            _bind_file(staging / f"{purpose}.sqlite", workspace_uid=target.uid, purpose=purpose)
        if destination.exists():
            raise RuntimeError("Destination appeared during adoption; originals remain unchanged")
        staging.rename(destination)
        return target
    finally:
        if staging.exists():
            shutil.rmtree(staging)
