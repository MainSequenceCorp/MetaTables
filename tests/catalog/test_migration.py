"""Build a fresh catalog from the packaged migration chain."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from api.backend.persistence.models import Base


def test_clean_install_migration_matches_catalog_metadata(tmp_path, monkeypatch):
    project = Path(__file__).resolve().parents[2]
    database_url = f"sqlite:///{tmp_path / 'catalog.sqlite'}"
    monkeypatch.setenv("METATABLES_CATALOG_DATABASE_URL", database_url)
    config = Config(str(project / "alembic.ini"))
    config.set_main_option("script_location", str(project / "api/backend/migrations"))

    command.upgrade(config, "head")
    engine = create_engine(database_url)
    try:
        assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    command.check(config)


def test_catalog_uses_the_declared_postgresql_driver_without_connecting():
    from api.backend.persistence.database import create_catalog_engine
    engine = create_catalog_engine('postgresql://postgres@127.0.0.1/metatables_test_catalog')
    try:
        assert engine.dialect.driver == 'psycopg2'
    finally:
        engine.dispose()


def test_source_engine_upgrade_preserves_registrations_and_default_uniqueness(tmp_path, monkeypatch):
    from uuid import uuid4
    import pytest
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session
    from api.backend.persistence.models import DataSource

    project = Path(__file__).resolve().parents[2]
    database_url = f"sqlite:///{tmp_path / 'catalog.sqlite'}"
    monkeypatch.setenv("METATABLES_CATALOG_DATABASE_URL", database_url)
    config = Config(str(project / "alembic.ini"))
    config.set_main_option("script_location", str(project / "api/backend/migrations"))
    command.upgrade(config, "0012_data_source_registry")
    engine = create_engine(database_url)
    uid, owner = uuid4(), uuid4()
    configuration = {'host': 'db.example.test', 'password_secret_uid': str(uuid4())}
    try:
        with Session(engine) as session:
            session.add(DataSource(uid=uid, created_by_user_uid=owner, display_name='Keep me',
                class_type='postgresql', configuration=configuration, is_default=True))
            session.commit()
        command.upgrade(config, "head")
        with Session(engine) as session:
            original = session.get(DataSource, uid)
            assert original.configuration == configuration and original.is_default
            assert original.created_by_user_uid == owner
            session.add(DataSource(created_by_user_uid=owner, display_name='Not a second default',
                class_type='postgresql', configuration=configuration, is_default=True))
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()
            mysql = DataSource(created_by_user_uid=owner, display_name='MySQL',
                class_type='mysql', configuration={})
            session.add(mysql)
            session.commit()
            mysql_uid = mysql.uid
        with pytest.raises(RuntimeError, match='Remove MySQL and MSSQL registrations'):
            command.downgrade(config, "0012_data_source_registry")
        with Session(engine) as session:
            assert session.get(DataSource, uid).configuration == configuration
            session.delete(session.get(DataSource, mysql_uid))
            session.commit()
        command.downgrade(config, "0012_data_source_registry")
        with Session(engine) as session:
            assert session.get(DataSource, uid).is_default
    finally:
        engine.dispose()
