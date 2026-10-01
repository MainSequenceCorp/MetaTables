"""Inject failures into actual DDL acknowledgement and shared progress writes."""

import pytest
import sqlalchemy as sa

from metatables.api.backend.backends.contracts import CatalogConfigurationError
from metatables.api.backend.operations.bootstrap_migrations import read_progress, validate_progress
from metatables.api.backend.persistence.database import upgrade_catalog


def test_lost_ddl_acknowledgement_requires_repair_or_atomic_rollback(engine, backend):
    def fail(connection, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("CREATE TABLE DATA_SOURCE"):
            raise RuntimeError("simulated lost DDL acknowledgement")

    sa.event.listen(engine, "after_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="lost DDL"):
            upgrade_catalog(engine)
    finally:
        sa.event.remove(engine, "after_cursor_execute", fail)
    if backend.catalog.transactional_ddl:
        assert "data_source" not in sa.inspect(engine).get_table_names()
        upgrade_catalog(engine)
    else:
        assert "data_source" in sa.inspect(engine).get_table_names()
        with pytest.raises(CatalogConfigurationError, match="outcome_unknown"):
            upgrade_catalog(engine)


def test_acknowledged_steps_resume_after_process_interruption(engine, backend, monkeypatch):
    import metatables.api.backend.operations.bootstrap_migrations as bootstrap

    original = bootstrap.save
    stopped = False

    def interrupt(connection, record):
        nonlocal stopped
        original(connection, record)
        if not stopped and any(
            step["object"] == "data_source" and step["status"] == "applied"
            for step in record["steps"].values()
        ):
            stopped = True
            raise RuntimeError("process stopped between steps")

    if backend.catalog.transactional_ddl:
        # Simulate the process failing after DDL, before its transaction commits.
        def stop(connection, cursor, statement, params, context, executemany):
            if statement.lstrip().upper().startswith("CREATE TABLE DATA_SOURCE"):
                raise RuntimeError("process stopped between steps")

        sa.event.listen(engine, "after_cursor_execute", stop)
        try:
            with pytest.raises(RuntimeError):
                upgrade_catalog(engine)
        finally:
            sa.event.remove(engine, "after_cursor_execute", stop)
    else:
        monkeypatch.setattr(bootstrap, "save", interrupt)
        with pytest.raises(RuntimeError):
            upgrade_catalog(engine)
        monkeypatch.setattr(bootstrap, "save", original)
    upgrade_catalog(engine)
    with engine.connect() as connection:
        assert read_progress(connection)["status"] == "complete"


def test_schema_drift_is_rejected_without_automatic_repair(engine):
    from metatables.api.backend.backends.registry import engine_descriptor
    from metatables.api.backend.operations.catalog_schema import validate_system_schema

    upgrade_catalog(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE grant_audit")
    with (
        engine.connect() as connection,
        pytest.raises(CatalogConfigurationError, match="table_missing"),
    ):
        validate_system_schema(connection, engine_descriptor(engine.dialect.name).catalog)


def test_matching_index_name_does_not_hide_a_missing_unique_constraint(engine, backend):
    from metatables.api.backend.operations.catalog_schema import validate_system_schema
    from metatables.api.backend.persistence.models import DataSource

    upgrade_catalog(engine)
    original = next(
        index for index in DataSource.__table__.indexes if index.name == "uq_source_runtime"
    )
    quote = engine.dialect.identifier_preparer.quote
    with engine.begin() as connection:
        connection.execute(sa.schema.DropIndex(original))
        connection.exec_driver_sql(
            f"CREATE INDEX {quote(original.name)} ON {quote('data_source')} ({quote('is_runtime')})"
        )
    with (
        engine.connect() as connection,
        pytest.raises(CatalogConfigurationError, match="index_definition_drift"),
    ):
        validate_system_schema(connection, backend.catalog)


def test_definitely_rejected_ddl_can_resume(engine):
    def reject(connection, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("CREATE TABLE DATA_SOURCE"):
            return "CREATE TABLE", ()
        return statement, params

    sa.event.listen(engine, "before_cursor_execute", reject, retval=True)
    try:
        with pytest.raises(sa.exc.DBAPIError):
            upgrade_catalog(engine)
    finally:
        sa.event.remove(engine, "before_cursor_execute", reject)
    upgrade_catalog(engine)
    with engine.connect() as connection:
        assert read_progress(connection)["status"] == "complete"


def test_concurrent_bootstrap_is_serialized(engine, backend):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    first_inside, second_started, second_inside, release = (Event() for _ in range(4))

    def first():
        with backend.catalog.bootstrap_lock(engine):
            first_inside.set()
            assert release.wait(30)
            upgrade_catalog(engine)

    def second():
        second_started.set()
        with backend.catalog.bootstrap_lock(engine):
            second_inside.set()
            upgrade_catalog(engine)

    with ThreadPoolExecutor(max_workers=2) as workers:
        one = workers.submit(first)
        assert first_inside.wait(10)
        two = workers.submit(second)
        try:
            assert second_started.wait(10)
            assert not second_inside.wait(0.2)
        finally:
            release.set()
        one.result(timeout=60)
        two.result(timeout=60)
    with engine.connect() as connection:
        assert read_progress(connection)["status"] == "complete"
