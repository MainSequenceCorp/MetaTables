"""A run of an updater with no dependencies makes four requests (MetaTables #154).

In the hosted Production Environment each request costs one to seven seconds, so a
one-shot write is as slow as its request count. A registered updater with no
dependencies reads its update, starts (which also records its node as running),
inserts its rows (which also advances the table's statistics and returns them) and
ends. Nothing else is sent.
"""

from __future__ import annotations

import sys
from urllib.parse import urlsplit

import pytest
import requests

from metatables.migrations.runner import run_migration
from tests.e2e.test_application_owned_migrations import author
from tests.e2e.test_index_statistics_keys import (  # noqa: F401
    ACCOUNT,
    DAY,
    PACKAGE,
    ReadingConfig,
    ReadingUpdater,
    application,
    readings,
)
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime  # noqa: F401

ROWS = {"days": 3}


class GrowingReadings(ReadingUpdater):
    def update(self):
        return readings(ROWS["days"])


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_run_with_no_dependencies_makes_four_requests(api_runtime, application, monkeypatch):
    author(application)
    assert run_migration(f"{PACKAGE}.migrations:migration")["migrated"]
    models = sys.modules[f"{PACKAGE}.models"]

    def run():
        failed, written = GrowingReadings(config=ReadingConfig(), output_table=models.Reading).run()
        assert not failed
        return written

    ROWS["days"] = 3
    run()  # registers the update and its (empty) dependency tree

    sent = []
    send = requests.Session.request

    def record(session, method, url, *args, **kwargs):
        path = urlsplit(url).path
        # A loopback API's runtime context is read for every operation by design; a
        # hosted API's is kept for the process (runtime_context.get_runtime_context).
        if url.startswith(api_runtime.url) and path != "/runtime-context/":
            sent.append(f"{method} {path}")
        return send(session, method, url, *args, **kwargs)

    monkeypatch.setattr(requests.Session, "request", record)
    ROWS["days"] = 4
    updater = GrowingReadings(config=ReadingConfig(), output_table=models.Reading)
    failed, written = updater.run()
    assert not failed and len(written) == 1
    assert [line.split(" ", 1)[0] + " " + line.rsplit("/", 2)[-2] for line in sent] == [
        "GET time-index-table-updates",
        "PATCH set-start-of-execution",
        "POST insert-data-into-table",
        "PATCH set-end-of-execution",
    ], sent
    # The run's statistics come from the insert, not from another read.
    assert updater.update_statistics.get_last_update_for_identity(ACCOUNT) is not None


class OtherReadings(ReadingUpdater):
    def update(self):
        return readings(1)


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_run_that_skipped_its_dependency_lookup_rebuilds_links_it_no_longer_declares(
    api_runtime, application
):
    author(application)
    assert run_migration(f"{PACKAGE}.migrations:migration")["migrated"]
    models = sys.modules[f"{PACKAGE}.models"]
    other = OtherReadings(config=ReadingConfig(), output_table=models.Reading)
    ROWS["days"] = 3
    assert not GrowingReadings(config=ReadingConfig(), output_table=models.Reading).run()[0]
    # The update keeps a registered link its source no longer declares.
    other.verify_and_build_remote_objects()
    node = GrowingReadings(config=ReadingConfig(), output_table=models.Reading)
    node.table_update.connect_update_dependency(upstream_update_uid=str(other.table_update.uid))
    assert not node.table_update.get_all_dependencies_update_priority().empty

    ROWS["days"] = 4
    failed, written = GrowingReadings(config=ReadingConfig(), output_table=models.Reading).run()
    assert not failed and len(written) == 1
    rebuilt = GrowingReadings(config=ReadingConfig(), output_table=models.Reading)
    assert rebuilt.table_update.get_all_dependencies_update_priority().empty
