"""A DataSource keeps its registration identity when its catalog is initialized."""
from contextlib import nullcontext
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from metatables.api.app.bootstrap import RuntimeBootstrap
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.app.runtime_control import write_state
from metatables.api.app.source_registrations import read_registry, reconcile_runtime
from metatables.api.backend.persistence.database import create_catalog_engine, upgrade_catalog
from metatables.api.backend.persistence.models import DataSource


def test_hosted_bootstrap_preserves_registered_datasource_uid(tmp_path, monkeypatch):
    configuration = tmp_path / "configuration.yaml"
    bootstrap = RuntimeBootstrap(RuntimeConfig(local_mode=False, configuration_path=configuration), None)
    uid, user = uuid4(), uuid4()
    bootstrap.selected_source_uid = str(uid)
    bootstrap.candidate = dict(display_name="Hosted", class_type="postgresql", configuration={
        "host": "db.example.invalid", "database_name": "tables", "database_user": "tables"})
    engine = create_catalog_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}", allow_sqlite=True)
    upgrade_catalog(engine)
    bootstrap.engine = engine
    bootstrap.factory = sessionmaker(engine, expire_on_commit=False)

    @dataclass
    class Source:
        uid: UUID | None = None

    bootstrap.backend = SimpleNamespace(source=Source())
    # Keep the actual migration/registration transaction; isolate hosted driver
    # and schema-access setup, which the engine contract tests cover separately.
    monkeypatch.setattr(bootstrap, "migration_lock", nullcontext)
    monkeypatch.setattr("metatables.api.backend.backends.registry.backend_for", lambda source:
        SimpleNamespace(access=SimpleNamespace(initialize=lambda session: None)))

    def inspect_registration():
        with bootstrap.factory() as session:
            row = session.scalar(select(DataSource).where(DataSource.is_runtime.is_(True)))
            bootstrap.status = "ready" if row else "registration_required"
            bootstrap.uid = row.uid if row else None
    monkeypatch.setattr(bootstrap, "inspect", inspect_registration)
    try:
        bootstrap.migrate(user)
        with bootstrap.factory() as session:
            rows = session.scalars(select(DataSource)).all()
            assert len(rows) == 1
            assert rows[0].uid == uid
            assert rows[0].is_runtime and rows[0].is_default
        assert bootstrap.uid == uid
        bootstrap.migrate(user)
        with bootstrap.factory() as session:
            assert session.scalar(select(DataSource.uid)) == uid
    finally:
        bootstrap.close()


def test_legacy_runtime_alias_is_reconciled_without_losing_other_sources(tmp_path):
    bootstrap = RuntimeBootstrap(RuntimeConfig(local_mode=False,
        configuration_path=tmp_path / "configuration.yaml"), None)
    alias, canonical, other = uuid4(), uuid4(), uuid4()
    config = {"host": "db.example.invalid", "database_name": "tables", "database_user": "tables"}
    bootstrap.candidate = dict(display_name="Hosted", class_type="postgresql", configuration=config)
    bootstrap.selected_source_uid = str(alias)
    from datetime import datetime, timezone
    row = DataSource(uid=canonical, display_name="Hosted", class_type="postgresql", configuration=config,
        status="AVAILABLE", storage_access_mode="read_write", created_at=datetime.now(timezone.utc))
    path = bootstrap.saved_path.with_name("runtime-source-candidates.json")
    path.parent.mkdir(parents=True)
    original = {"uid": str(alias), **bootstrap.candidate}
    untouched = {"uid": str(other), "display_name": "Another source"}
    write_state(path, {str(alias): original, str(other): untouched})
    reconcile_runtime(bootstrap, row, persist=False)
    saved = read_registry(path)
    assert set(saved) == {str(canonical), str(other)}
    assert saved[str(other)] == untouched
    assert saved[str(canonical)]["configuration"] == config
    assert bootstrap.selected_source_uid == str(canonical)
    restarted = RuntimeBootstrap(bootstrap.config, None)
    assert restarted.initial_candidate() == bootstrap.candidate
    assert restarted.selected_source_uid == str(canonical)
