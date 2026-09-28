"""Runtime catalog setup cannot silently select an unrelated database."""

import pytest

from api.backend.persistence.database import catalog_database_url, create_catalog_engine


def test_catalog_url_is_required(monkeypatch):
    monkeypatch.delenv("METATABLES_CATALOG_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="METATABLES_CATALOG_DATABASE_URL"):
        catalog_database_url()


def test_sqlite_requires_explicit_test_flag():
    with pytest.raises(ValueError, match="requires PostgreSQL"):
        create_catalog_engine("sqlite+pysqlite:///:memory:")
    engine = create_catalog_engine(
        "sqlite+pysqlite:///:memory:", allow_sqlite_for_tests=True
    )
    try:
        assert engine.dialect.name == "sqlite"
    finally:
        engine.dispose()
