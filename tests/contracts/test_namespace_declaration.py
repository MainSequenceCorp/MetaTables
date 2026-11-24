"""How a table declares its namespaces in code (ADR 0028)."""

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from metatables import PlatformManagedMetaTable, compute_metatable_contract_hash
from metatables.migrations import (
    _changed_authored_metadata,
    _validate_alembic_registry_catalog_state,
    build_alembic_version_metatable,
)
from metatables.models.namespace import MetaTableNamespaceRef
from metatables.models.sqlalchemy_contracts import (
    _resolve_namespaces,
    external_registered_registration_request_from_sqlalchemy_model,
)


class Base(DeclarativeBase):
    pass


class AlpacaBase(PlatformManagedMetaTable):
    __abstract__ = True
    __metatable_namespace__ = "alpaca-connectors"


class MarketData:
    __metatable_namespaces__ = ("alpaca-market-data",)


class Tradable:
    __metatable_namespaces__ = "alpaca-tradable"


class Bars(MarketData, AlpacaBase, Base):
    __tablename__ = "declaration__bars"
    __metatable_identifier__ = "declaration.bars"
    id: Mapped[int] = mapped_column(primary_key=True)


class Quotes(Tradable, MarketData, AlpacaBase, Base):
    __tablename__ = "declaration__quotes"
    __metatable_identifier__ = "declaration.quotes"
    __metatable_namespaces__ = ("alpaca-realtime", "alpaca-market-data")
    id: Mapped[int] = mapped_column(primary_key=True)


class Orders(AlpacaBase, Base):
    __tablename__ = "declaration__orders"
    __metatable_identifier__ = "declaration.orders"
    id: Mapped[int] = mapped_column(primary_key=True)


class Moved(MarketData, AlpacaBase, Base):
    __tablename__ = "declaration__moved"
    __metatable_identifier__ = "declaration.moved"
    __metatable_namespace__ = "alpaca-archive"
    id: Mapped[int] = mapped_column(primary_key=True)


def test_a_table_joins_a_subset_by_having_its_base():
    assert _resolve_namespaces(Orders, namespace=None) == ["alpaca-connectors"]
    assert _resolve_namespaces(Bars, namespace=None) == ["alpaca-connectors", "alpaca-market-data"]
    # A table adds names of its own; the names of every base are collected once.
    assert _resolve_namespaces(Quotes, namespace=None) == [
        "alpaca-connectors", "alpaca-realtime", "alpaca-market-data", "alpaca-tradable"]
    # __metatable_namespace__ still replaces what the base set, as it always did.
    assert _resolve_namespaces(Moved, namespace=None) == ["alpaca-archive", "alpaca-market-data"]


def test_the_registration_request_carries_every_namespace():
    request = Bars.build_registration_request(data_source_uid="00000000-0000-0000-0000-000000000001")
    assert request.namespaces == ["alpaca-connectors", "alpaca-market-data"]
    assert "namespace" not in request.model_dump()


def test_a_version_table_stays_in_its_applications_namespace():
    """Its base class sets a default namespace that every application replaces."""
    version = build_alembic_version_metatable(
        class_name="DeclarationVersion", namespace="alpaca-connectors",
        identifier="declaration.alembic_version", schema="public", table_name="declaration__alembic_version")
    request = version.build_registration_request(
        migration_package="declaration", migration_namespace="alpaca-connectors",
        data_source_uid="00000000-0000-0000-0000-000000000001")
    assert request.namespaces == ["alpaca-connectors"]


def test_a_core_table_declares_namespaces_in_its_info():
    positions = sa.Table(
        "declaration_positions", sa.MetaData(), sa.Column("id", sa.Integer, primary_key=True),
        info={"namespace": "positions", "namespaces": ["risk"]})
    request = external_registered_registration_request_from_sqlalchemy_model(
        positions, data_source_uid="00000000-0000-0000-0000-000000000001", identifier="declaration.positions")
    assert request.namespaces == ["positions", "risk"]


def test_one_namespace_keeps_the_contract_fingerprint_it_had():
    one = compute_metatable_contract_hash(Orders)
    assert one == compute_metatable_contract_hash(Orders, namespace="alpaca-connectors")
    assert compute_metatable_contract_hash(Bars) != compute_metatable_contract_hash(Bars, namespace="other")


def _table(*namespaces):
    return SimpleNamespace(
        description=None, labels=[], table_contract={"columns": []},
        namespaces=[MetaTableNamespaceRef(uid=str(i), name=name, source=source)
                    for i, (name, source) in enumerate(namespaces)])


def test_a_migration_sends_namespaces_only_when_the_code_and_the_catalog_differ():
    metadata = {"description": None, "labels": [], "columns": [],
                "namespaces": ["Alpaca-Connectors", "alpaca-market-data"]}
    same = _table(("alpaca-connectors", "declared"), ("alpaca-market-data", "declared"), ("risk", "manual"))
    assert _changed_authored_metadata(same, metadata) == {}
    # A membership a person added does not count as declared: the code still has to claim it.
    by_hand = _table(("alpaca-connectors", "declared"), ("alpaca-market-data", "manual"))
    assert _changed_authored_metadata(by_hand, metadata) == {"namespaces": metadata["namespaces"]}
    dropped = _table(("alpaca-connectors", "declared"), ("alpaca-market-data", "declared"),
                     ("alpaca-old", "declared"))
    assert _changed_authored_metadata(dropped, metadata) == {"namespaces": metadata["namespaces"]}


def test_the_version_table_check_accepts_further_namespaces():
    request = SimpleNamespace(
        identifier="declaration.alembic_version", namespaces=["alpaca-connectors"], data_source_uid="source",
        table_contract={"physical": {"schema": "public", "table_name": "declaration__alembic_version"}})

    def row(*names):
        return SimpleNamespace(
            uid="uid", identifier="declaration.alembic_version", management_mode="platform_managed",
            schema_management_mode="alembic_managed", alembic_version_meta_table_uid=None, provisioning_status="active",
            migration_package="declaration", migration_namespace="alpaca-connectors",
            migration_provider_key="declaration:alpaca-connectors", physical_schema="public",
            physical_table_name="declaration__alembic_version",
            namespaces=[MetaTableNamespaceRef(uid=name, name=name) for name in names])

    arguments = dict(request=request, migration_package="declaration", migration_namespace="alpaca-connectors",
                     migration_provider_key="declaration:alpaca-connectors")
    _validate_alembic_registry_catalog_state(row("alpaca-connectors", "audit"), **arguments)
    with pytest.raises(RuntimeError, match="expected to include"):
        _validate_alembic_registry_catalog_state(row("audit"), **arguments)
