"""Runtime catalog setup cannot silently select an unrelated database."""

import pytest

from metatables.api.backend.persistence.database import create_catalog_engine


def test_runtime_database_is_explicit(monkeypatch):
    monkeypatch.setenv("METATABLES_CATALOG_DATABASE_URL", "postgresql://unselected/database")
    with pytest.raises(TypeError):
        create_catalog_engine()


def test_sqlite_requires_explicit_test_flag():
    with pytest.raises(ValueError, match="Runtime SQLite must be explicitly enabled"):
        create_catalog_engine("sqlite+pysqlite:///:memory:")
    engine = create_catalog_engine(
        "sqlite+pysqlite:///:memory:", allow_sqlite_for_tests=True
    )
    try:
        assert engine.dialect.name == "sqlite"
    finally:
        engine.dispose()
