"""SQLite keeps ``ledger.account`` as ``ledger__account`` in its one file (ADR 0042)."""

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, aliased, mapped_column

from metatables.compiled_sql.sqlite import DRIVER


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "account"
    __table_args__ = (sa.Index("ix__ledger__account__code", "code"), {"schema": "ledger"})
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str]


class SalesOrder(Base):
    __tablename__ = "order"
    __table_args__ = {"schema": "sales"}
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(sa.ForeignKey("ledger.account.id"))


class PurchaseOrder(Base):
    __tablename__ = "order"
    __table_args__ = {"schema": "purchasing"}
    id: Mapped[int] = mapped_column(primary_key=True)
    note: Mapped[str | None]


class Plain(Base):
    """Without a namespace, and with a name that only looks like one."""
    __tablename__ = "raw__import"
    id: Mapped[int] = mapped_column(primary_key=True)


@pytest.fixture
def engine(tmp_path):
    engine = sa.create_engine(
        f"{DRIVER}:///{tmp_path / 'data.db'}", namespaces=("ledger", "sales", "purchasing"))
    sa.event.listen(engine, "connect", lambda connection, _record: connection.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def test_each_namespace_has_its_own_table_of_a_name(engine):
    with engine.connect() as connection:
        stored = set(connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table'").scalars())
    assert stored == {"ledger__account", "sales__order", "purchasing__order", "raw__import"}


def test_statements_reach_the_tables_of_every_namespace(engine):
    with Session(engine) as session:
        session.add(Account(id=1, code="a"))
        session.flush()
        session.add_all([SalesOrder(id=1, account_id=1), PurchaseOrder(id=1, note="n"), Plain(id=7)])
        session.commit()
        other = aliased(Account)
        joined = sa.select(Account.code, SalesOrder.id, PurchaseOrder.note).join(SalesOrder).join(
            PurchaseOrder, PurchaseOrder.id == SalesOrder.id)
        assert session.execute(joined).all() == [("a", 1, "n")]
        recent = sa.select(SalesOrder).cte("recent")
        nested = sa.select(other.code).where(other.id.in_(sa.select(SalesOrder.account_id))).join(recent, sa.true())
        assert session.execute(nested).all() == [("a",)]
        # A value that reads like a table's name is a value.
        upsert = sqlite_insert(Account).values(id=1, code="ledger.account")
        session.execute(upsert.on_conflict_do_update(index_elements=["id"], set_={"code": upsert.excluded.code}))
        assert session.scalar(
            sa.select(Account.code).where(Account.code == sa.literal_column("'ledger.account'"))) == "ledger.account"
        session.execute(sa.update(Account).where(Account.id == 1).values(code="b"))
        session.execute(sa.delete(PurchaseOrder).where(PurchaseOrder.id == 1))
        session.commit()
        assert session.scalars(sa.select(Plain.id)).all() == [7]


def test_a_foreign_key_between_namespaces_is_enforced(engine):
    with Session(engine) as session, pytest.raises(sa.exc.IntegrityError, match="FOREIGN KEY"):
        session.add(SalesOrder(id=9, account_id=999))
        session.commit()


def test_reflection_gives_the_namespaces_back(engine):
    inspector = sa.inspect(engine)
    assert inspector.get_table_names(schema="ledger") == ["account"]
    assert inspector.get_table_names() == ["raw__import"]
    assert inspector.has_table("order", schema="sales") and not inspector.has_table("order")
    assert [index["name"] for index in inspector.get_indexes("account", schema="ledger")] == [
        "ix__ledger__account__code"]
    key, = inspector.get_foreign_keys("order", schema="sales")
    assert (key["referred_schema"], key["referred_table"]) == ("ledger", "account")


def test_autogenerate_finds_nothing_to_do(engine):
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"include_schemas": True})
        assert compare_metadata(context, Base.metadata) == []


def test_a_temporary_table_never_stands_in_for_a_stored_one(engine):
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TEMP TABLE ledger__account (id INTEGER, code TEXT)")
        connection.exec_driver_sql("INSERT INTO temp.ledger__account VALUES (1, 'shadow')")
        assert connection.execute(sa.select(Account.code)).all() == []


def test_several_rows_with_a_value_from_another_namespace_are_inserted(engine):
    """SQLAlchemy finds the VALUES to repeat by their text, so that has to be the joined one too."""
    with engine.begin() as connection:
        connection.execute(sa.insert(PurchaseOrder).values(id=7))
        latest = sa.select(sa.func.max(PurchaseOrder.id)).scalar_subquery()
        rows = connection.execute(
            sa.insert(Account).values(id=sa.bindparam("number") + latest).returning(Account.id, Account.code),
            [{"number": 1, "code": "a"}, {"number": 2, "code": "b"}])
        assert rows.all() == [(8, "a"), (9, "b")]


def test_a_dollar_sign_in_a_name_is_part_of_it():
    table = sa.Table("rate$old", sa.MetaData(), sa.Column("id", sa.Integer), schema="ledger")
    engine = sa.create_engine(f"{DRIVER}://", namespaces=("ledger",))
    table.metadata.create_all(engine)
    assert sa.inspect(engine).get_table_names("ledger") == ["rate$old"]
