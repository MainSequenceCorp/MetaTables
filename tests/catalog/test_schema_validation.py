"""Schema validation batches reflection without retaining stale schema evidence."""

from collections import Counter

import pytest
from sqlalchemy.engine.reflection import Inspector

from metatables.api.backend.backends.catalog import SQLiteCatalog
from metatables.api.backend.backends.contracts import CatalogConfigurationError
from metatables.api.backend.operations.catalog_schema import validate_system_schema
from metatables.api.backend.persistence.database import create_catalog_engine, upgrade_catalog
from metatables.api.backend.persistence.models import Base


@pytest.fixture
def schema(tmp_path):
    engine = create_catalog_engine(f"sqlite:///{tmp_path / 'runtime.sqlite'}", allow_sqlite=True)
    upgrade_catalog(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def test_each_metadata_kind_is_reflected_once_for_only_system_tables(schema, monkeypatch):
    with schema.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE unrelated_application_table (value INTEGER)")
    kinds = ("columns", "pk_constraint", "foreign_keys", "indexes", "unique_constraints", "check_constraints")
    calls = Counter()

    for kind in kinds:
        original = getattr(Inspector, f"get_multi_{kind}")

        def bulk(inspector, *, filter_names, schema=None, kind=kind, original=original):
            assert set(filter_names) == set(Base.metadata.tables)
            calls[kind] += 1
            return original(inspector, schema=schema, filter_names=filter_names)

        monkeypatch.setattr(Inspector, f"get_multi_{kind}", bulk)
        monkeypatch.setattr(Inspector, f"get_{kind}", lambda *a, **kw: pytest.fail("Per-table reflection requested"))

    with schema.connect() as connection:
        validate_system_schema(connection, SQLiteCatalog())
    assert calls == Counter(dict.fromkeys(kinds, 1))


@pytest.mark.parametrize(("ddl", "error"), [
    (["DROP TABLE grant_audit"], "catalog_required_table_missing"),
    (["ALTER TABLE meta_table DROP COLUMN created_by_user_uid"], "catalog_column_definition_drift"),
    (["DROP INDEX uq_source_runtime"], "catalog_unique_constraint_or_index_missing"),
    (["DROP INDEX uq_source_runtime", "CREATE INDEX uq_source_runtime ON data_source (is_runtime)"], "catalog_index_definition_drift"),
    (["DROP INDEX uq_source_runtime", "CREATE UNIQUE INDEX uq_source_runtime ON data_source (is_runtime) WHERE is_runtime = 0"], "catalog_index_predicate_drift"),
])
def test_later_validation_reads_schema_again_and_rejects_drift(schema, ddl, error):
    with schema.begin() as connection:
        validate_system_schema(connection, SQLiteCatalog())
        for statement in ddl:
            connection.exec_driver_sql(statement)
        with pytest.raises(CatalogConfigurationError, match=error):
            validate_system_schema(connection, SQLiteCatalog())
