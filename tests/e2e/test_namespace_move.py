"""Moving a table to another namespace is a migration: its name in SQL changes (ADR 0042)."""

import sqlite3
from contextlib import closing
from uuid import UUID

import pytest

from metatables import MetaTable, upgrade_application
from metatables.client.runtime_context import get_runtime_context
from tests.e2e import test_table_rename as rename
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE, TARGET = rename.PACKAGE, "renamed_archive"
without_identifier = rename.without_identifier
pytestmark = pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
CREATE = (f"    op.create_table('item', sa.Column('id', sa.Integer(), primary_key=True), "
          f"sa.Column('name', sa.String(32)), schema='{TARGET}')\n")
COPY = (f"    old, new = (sa.table('item', sa.column('id'), sa.column('name'), schema=name)\n"
        f"                for name in ('{PACKAGE}', '{TARGET}'))\n"
        "    op.execute(new.insert().from_select(['id', 'name'], sa.select(old.c.id, old.c.name)))\n")
DROP = f"    op.drop_table('item', schema='{PACKAGE}')"


def write_moved(root):
    rename.write_models(root, rename.OLD, identifier=None, child=False)
    models = root / "src" / PACKAGE / "models.py"
    models.write_text(models.read_text().replace(
        f"__metatable_namespace__ = '{PACKAGE}'", f"__metatable_namespace__ = '{TARGET}'"))


def database(api_runtime):
    source = api_runtime.app.state.runtime.data_sources.get(
        UUID(get_runtime_context().data_source["uid"]))
    return closing(sqlite3.connect(source.connection.path))


def test_changing_only_the_model_is_refused(api_runtime, without_identifier):
    """A new, empty table would otherwise take the place of the one that holds the rows."""
    write_moved(without_identifier)
    rename.load()
    result = rename.autogenerate()
    assert result.exit_code != 0
    assert "copy its rows in a revision before one that drops it" in str(result.exception)
    with pytest.raises(ValueError, match="cannot be renamed into another namespace.*Nothing was migrated"):
        upgrade_application(rename.load())
    assert rename.table_named(rename.OLD) is not None


def test_a_revision_that_copies_the_rows_moves_them(api_runtime, without_identifier):
    before = rename.table_named(rename.OLD)
    with database(api_runtime) as connection, connection:
        connection.execute(f"INSERT INTO {PACKAGE}__item (id, name) VALUES (1, 'first')")
    rename.revise(without_identifier, CREATE + COPY, "    pass")
    migration = rename.revise(without_identifier, DROP, "    pass", number="0003",
                              models=lambda: write_moved(without_identifier))
    assert upgrade_application(migration)["ok"]
    with database(api_runtime) as connection:
        assert connection.execute(f"SELECT id, name FROM {TARGET}__item").fetchall() == [(1, "first")]
    [table] = MetaTable.filter(namespace=TARGET)
    # It is another table to the catalog: roles and labels set by hand stay with the old one.
    assert table.relation == (TARGET, "item") and table.uid != before.uid
    assert rename.table_named(rename.OLD) is None and not rename.has_table(api_runtime, rename.OLD)
