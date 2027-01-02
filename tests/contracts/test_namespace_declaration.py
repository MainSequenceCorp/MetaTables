"""How a table declares its namespace in code: the schema it is in (ADR 0042)."""

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from metatables import PlatformManagedMetaTable, compute_metatable_contract_hash
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement
from metatables.contracts.namespaces import NamespaceNameError
from metatables.migrations import (
    _validate_alembic_registry_catalog_state,
    build_alembic_version_metatable,
    build_metatable_model_registry,
)
from metatables.models.encryption import bound_name
from metatables.models.schema_names import sqlalchemy_naming_convention
from metatables.models.sqlalchemy_contracts import (
    external_registered_registration_request_from_sqlalchemy_model,
    platform_managed_registration_request_from_sqlalchemy_model,
)

SOURCE = "00000000-0000-0000-0000-000000000001"


class Base(DeclarativeBase):
    metadata = sa.MetaData(naming_convention=sqlalchemy_naming_convention())


class LedgerBase(PlatformManagedMetaTable):
    __abstract__ = True
    __metatable_namespace__ = "ledger"


class Account(LedgerBase, Base):
    __tablename__ = "account"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(index=True)


class Archive(LedgerBase, Base):
    __tablename__ = "archive"
    __metatable_namespace__ = "ERP-archive"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(sa.ForeignKey("ledger.account.id"))


def test_a_namespace_is_the_tables_schema():
    assert (Account.__table__.schema, Account.__table__.name) == ("ledger", "account")
    request = Account.build_registration_request(data_source_uid=SOURCE)
    assert (request.namespace, request.physical_schema) == ("ledger", "ledger")
    assert request.table_contract.physical.schema_ == "ledger"
    assert request.table_contract.physical.table_name == "account"


def test_a_declared_name_is_cleaned_as_the_api_cleans_it():
    """A model replaces the namespace its base set, and ``ERP-archive`` is one schema everywhere."""
    request = Archive.build_registration_request(data_source_uid=SOURCE)
    assert (Archive.__table__.schema, request.namespace, request.physical_schema) == (
        "erp_archive", "erp_archive", "erp_archive")


def test_index_names_carry_the_namespace():
    assert {index.name for index in Account.__table__.indexes} == {"ix__ledger__account__code"}


@pytest.mark.parametrize("name", ["public", "pg_audit", "9lives", "--"])
def test_a_name_no_engine_can_use_is_refused(name):
    class Base(DeclarativeBase):
        pass

    with pytest.raises(NamespaceNameError):
        type("Refused", (LedgerBase, Base), {
            "__module__": __name__, "__tablename__": "refused", "__metatable_namespace__": name,
            "id": mapped_column(sa.Integer, primary_key=True)})


def test_a_schema_that_is_not_the_namespace_is_refused():
    with pytest.raises(ValueError, match="ledger"):
        type("Elsewhere", (LedgerBase, Base), {
            "__module__": __name__, "__tablename__": "elsewhere", "__table_args__": {"schema": "sales"},
            "id": mapped_column(sa.Integer, primary_key=True)})


def test_hand_written_sql_gets_the_name_the_engine_knows():
    assert Account.sql_name(dialect="postgresql") == "ledger.account"
    assert Account.sql_name(dialect="sqlite") == "ledger__account"
    order = sa.Table("order", sa.MetaData(), sa.Column("id", sa.Integer), schema="sales")
    statement = sa.select(order.c.id)
    compiled = {
        dialect: compile_sqlalchemy_statement(
            statement, operation="select", data_source_uid=SOURCE, dialect=dialect).statement.sql
        for dialect in ("postgresql", "sqlite", "mysql")}
    assert 'sales."order"' in compiled["postgresql"]
    assert 'main."sales__order"' in compiled["sqlite"]
    assert "sales.`order`" in compiled["mysql"]


def test_a_core_table_is_registered_in_its_namespace():
    def request(**options):
        positions = sa.Table("positions", sa.MetaData(), sa.Column("id", sa.Integer, primary_key=True),
                             info={"namespace": "risk"}, **options)
        return platform_managed_registration_request_from_sqlalchemy_model(
            positions, data_source_uid=SOURCE, identifier="risk.positions")

    registered = request(schema="risk")
    assert (registered.namespace, registered.physical_schema) == ("risk", "risk")
    # Its statements and revisions would be about a table of the default schema.
    with pytest.raises(ValueError, match="names no schema.*schema='risk'"):
        request()


def test_an_external_table_needs_no_declared_namespace():
    """Its namespace is the schema it is in, which the API reads."""
    positions = sa.Table("positions", sa.MetaData(), sa.Column("id", sa.Integer, primary_key=True), schema="warehouse")
    request = external_registered_registration_request_from_sqlalchemy_model(
        positions, data_source_uid=SOURCE, identifier="positions")
    assert (request.namespace, request.physical_schema) == (None, "warehouse")


def test_a_version_table_is_in_its_applications_namespace():
    version = build_alembic_version_metatable(
        class_name="LedgerVersion", namespace="ledger", identifier="ledger.alembic_version")
    request = version.build_registration_request(
        migration_package="ledger", migration_namespace="ledger", data_source_uid=SOURCE)
    assert (request.namespace, request.physical_schema, request.table_contract.physical.table_name) == (
        "ledger", "ledger", "alembic_version")


def test_tables_of_one_name_in_two_namespaces_are_two_models():
    models = [type(f"Event{i}", (PlatformManagedMetaTable, Base), {
        "__module__": __name__, "__tablename__": "audit_event", "__metatable_namespace__": name,
        "id": mapped_column(sa.Integer, primary_key=True)}) for i, name in enumerate(("billing", "payroll"))]
    assert build_metatable_model_registry(models) == models


def test_a_contract_fingerprint_follows_the_namespace():
    assert compute_metatable_contract_hash(Account) == compute_metatable_contract_hash(Account, namespace="ledger")
    assert compute_metatable_contract_hash(Account) != compute_metatable_contract_hash(Archive)


@pytest.mark.parametrize("row", [
    {"physical_schema": "ledger", "physical_table_name": "account", "namespace": "ledger",
     "data_source": {"class_type": "timescale_db"}},
    {"physical_schema": "public", "physical_table_name": "ledger__account", "namespace": "ledger",
     "data_source": {"class_type": "sqlite"}},
])
def test_an_encrypted_value_is_bound_to_one_name_on_every_engine(row):
    assert bound_name(row) == "ledger.account"


def test_a_hosted_table_that_is_really_called_that_keeps_its_name():
    row = {"physical_schema": "public", "physical_table_name": "ledger__account", "namespace": "ledger",
           "data_source": {"class_type": "timescale_db"}}
    assert bound_name(row) == "ledger__account"


def test_the_version_table_check_refuses_another_namespace():
    request = SimpleNamespace(
        identifier="ledger.alembic_version", namespace="ledger", physical_schema="ledger", data_source_uid="source",
        table_contract={"physical": {"schema": "ledger", "table_name": "alembic_version"}})

    def row(name):
        return SimpleNamespace(
            uid="uid", identifier="ledger.alembic_version", management_mode="platform_managed",
            schema_management_mode="alembic_managed", alembic_version_meta_table_uid=None, provisioning_status="active",
            migration_package="ledger", migration_namespace="ledger", migration_provider_key="ledger:ledger",
            physical_schema="ledger", physical_table_name="alembic_version", namespace=name,
            relation=("ledger", "alembic_version"))

    arguments = dict(request=request, migration_package="ledger", migration_namespace="ledger",
                     migration_provider_key="ledger:ledger")
    _validate_alembic_registry_catalog_state(row("ledger"), **arguments)
    with pytest.raises(RuntimeError, match="namespace='audit'"):
        _validate_alembic_registry_catalog_state(row("audit"), **arguments)
