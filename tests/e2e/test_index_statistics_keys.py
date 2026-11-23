"""Stored statistics spell each coordinate key once, as the client looks it up (#140).

A producer writes rows keyed by a UUID, a boolean and a timestamp. The API rebuilds the
table's statistics from its rows after a chunk insert, a tail delete or a compiled-SQL
write and merges a refresh into them; the client merges the progress it computed. Each
spells a key in its JSON form, so the table keeps one entry per coordinate and the next
run continues from its own progress, on SQLite too, which stores a UUID as 32 hex
digits. The PostgreSQL case runs only with the disposable cluster of
`scripts/test_postgresql.py`.
"""

from __future__ import annotations

import importlib
import sys
from datetime import datetime, timezone
from uuid import UUID

import pandas as pd
import pytest
import requests
from pydantic import Field
from sqlalchemy import MetaData, insert

from metatables import (
    MetaTable,
    TimeIndexMetaTable,
    TimeIndexTableUpdateConfig,
    TimeIndexTableUpdater,
)
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement
from metatables.migrations.scaffold import scaffold_migration_package
from tests.e2e.test_application_owned_migrations import author, forget
from tests.e2e.test_compiled_sql_index_statistics import moments
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "key_app"
MODELS = '''
from datetime import datetime
from uuid import UUID
from sqlalchemy import Boolean, DateTime, Float, MetaData, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from metatables import PlatformTimeIndexMetaTable


class Base(DeclarativeBase):
    metadata = MetaData()


class Reading(PlatformTimeIndexMetaTable, Base):
    __tablename__ = "key_app_reading"
    __metatable_identifier__ = "key_app.reading"
    __metatable_namespace__ = "key_app"
    __time_index_name__ = "time_index"
    __index_names__ = ["time_index", "account_uid", "active", "as_of"]
    time_index: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    account_uid: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
'''
ACCOUNT = UUID("2c22742a-5df6-4467-a1e1-f5099be08541")
AS_OF = datetime(2026, 1, 2, tzinfo=timezone.utc)
DAY = [datetime(2026, 1, day, tzinfo=timezone.utc) for day in range(1, 5)]
SEEN = {}


@pytest.fixture
def application(tmp_path, monkeypatch):
    scaffold = scaffold_migration_package(
        code_repository_root=tmp_path, package=PACKAGE, module=f"{PACKAGE}.migrations", namespace=PACKAGE,
        metadata_ref=f"{PACKAGE}.models:Base.metadata", alembic_version_schema=None,
        alembic_version_table_name=f"{PACKAGE}_version", alembic_version_identifier=f"{PACKAGE}.version",
    )
    (scaffold.root.parent / "__init__.py").touch()
    (tmp_path / "src" / PACKAGE / "models.py").write_text(MODELS)
    (scaffold.root / "registry.py").write_text(
        f"from {PACKAGE}.models import Reading\n"
        "def metatable_provider_models():\n    return [Reading]\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    SEEN.clear()
    yield importlib.import_module(f"{PACKAGE}.migrations").migration
    forget([PACKAGE])


class ReadingConfig(TimeIndexTableUpdateConfig):
    days: int = Field(default=3, description="Leading sample days this producer writes.")


def readings(days):
    frame = pd.DataFrame({
        "time_index": pd.DatetimeIndex(DAY[:days], dtype="datetime64[ns, UTC]"),
        "account_uid": [ACCOUNT] * days, "active": [True] * days,
        "as_of": pd.DatetimeIndex([AS_OF] * days, dtype="datetime64[ns, UTC]"),
        "value": [float(day) for day in range(days)],
    })
    return frame.set_index(["time_index", "account_uid", "active", "as_of"])


class ReadingUpdater(TimeIndexTableUpdater):
    def dependencies(self):
        return {}

    def update(self):
        frame = readings(self.config.days)
        SEEN["progress"] = self.update_statistics.get_last_update_for_identity(ACCOUNT)
        SEEN["new_rows"] = len(self.update_statistics.filter_df_by_latest_value(frame))
        return frame


@pytest.mark.parametrize("api_runtime", ["sqlite", "postgresql"], indirect=True)
def test_statistics_keep_one_spelling_of_each_key_through_every_writer(api_runtime, application):
    from metatables.migrations.runner import run_migration

    author(application)
    assert run_migration(f"{PACKAGE}.migrations:migration")["migrated"]
    models = sys.modules[f"{PACKAGE}.models"]
    table = TimeIndexMetaTable.get(identifier="key_app.reading")
    uid = str(table.uid)

    def stored():
        response = requests.get(f"{api_runtime.url}/time-index-meta-tables/{uid}/get-stats/",
                                headers=api_runtime.headers(), timeout=10)
        assert response.status_code == 200, response.text
        return moments(response.json()["multi_index_stats"])

    def coordinate(moment):
        return {str(ACCOUNT): {"true": {"2026-01-02T00:00:00Z": moment}}}

    def run():
        failed, _ = ReadingUpdater(config=ReadingConfig(), output_table=models.Reading).run()
        assert not failed

    # The chunk insert's rebuild and the client's merged progress spell the key alike.
    run()
    assert stored()["index_progress"] == coordinate(DAY[2])
    # A tail delete rebuilds from the rows; the next run finds its progress and
    # writes only the deleted day again (before #140 it found none and wrote all three).
    assert table.delete_after_date(DAY[2], dimension_filters={"active": [True]})["deleted_count"] == 1
    assert stored()["index_progress"] == coordinate(DAY[1])
    run()
    assert SEEN == {"progress": coordinate(DAY[1])[str(ACCOUNT)], "new_rows": 1}
    # A compiled-SQL insert rebuilds and an updater refresh merges, both in that spelling.
    physical = MetaData()
    reading = models.Reading.__table__.to_metadata(physical, schema=None)
    written = MetaTable.execute_operation(compile_sqlalchemy_statement(insert(reading).values(
        time_index=DAY[3], account_uid=ACCOUNT, active=True, as_of=AS_OF, value=3.0,
    ), operation="insert"))
    assert written["index_statistics"] == {uid: "rebuilt"}
    assert stored()["index_progress"] == coordinate(DAY[3])
    refreshed = requests.get(f"{api_runtime.url}/time-index-table-updates/{uid}/set-last-update-index-time/",
                             headers=api_runtime.headers(), timeout=10)
    assert refreshed.status_code == 200, refreshed.text
    assert stored()["index_progress"] == coordinate(DAY[3])
