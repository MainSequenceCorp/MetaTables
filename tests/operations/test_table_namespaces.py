"""A table can be in several namespaces (ADR 0028)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogAccessError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.runtime_data_sources import (
    ConnectionSettings,
    RuntimeDataSource,
)
from metatables.api.backend.operations.register_catalog import register_catalog_entry
from metatables.api.backend.operations.table_namespaces import (
    LastNamespaceError,
    change_table_namespaces,
    reconcile_declared_namespaces,
)
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.memberships import namespaces_by_table
from metatables.api.backend.persistence.models import (
    Base,
    GrantAudit,
    MetaTableGrant,
    Namespace,
    NamespaceGrant,
)


def actor(*teams, admin=False, workload=False):
    return TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(teams),
                             is_admin=admin, check_workload=(lambda: workload))


@pytest.fixture
def catalog(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    source = RuntimeDataSource(
        uid=uuid4(), class_type="postgresql", status="AVAILABLE", storage_access_mode="read_write",
        connection=ConnectionSettings(
            host="127.0.0.1", port=5432, database_name="unused", database_user="unused", password=None,
            ssl_mode="disable", default_schema="public", default_charset=None, connection_timezone=None,
            tls_ca_certificate=None, tls_client_certificate=None, tls_client_key=None))
    with Session(engine) as session:
        def register(caller, name, namespaces):
            return register_catalog_entry(
                session=session, actor=caller, source=source, time_indexed=False, allow_new=True,
                payload={"data_source_uid": str(source.uid), "management_mode": "platform_managed",
                         "physical_table_name": name, "identifier": name, "namespaces": namespaces,
                         "table_contract": {"physical": {}, "columns": [
                             {"name": "id", "data_type": "string", "primary_key": True}]}})

        def names(table, source=None):
            return [item["name"] for item in namespaces_by_table(session, [table.uid])[table.uid]
                    if source is None or item["source"] == source]

        yield session, register, names
    engine.dispose()


def grant(session, name, principal, role, kind="user"):
    namespace = session.scalar(select(Namespace).where(Namespace.name == name))
    GrantRepository(session).set_namespace_grant(
        namespace_uid=namespace.uid, principal_kind=kind, principal_uid=principal, role=role)


def test_an_application_shares_part_of_its_tables_through_a_second_namespace(catalog):
    """One Job registers tables in two namespaces; a Team granted on the second reads only its tables."""
    session, register, names = catalog
    job, research = actor(workload=True), uuid4()
    reader = actor(research)
    bars = register(job, "bars", ["Alpaca-Connectors", "alpaca-market-data"]).table
    orders = register(job, "orders", ["alpaca-connectors"]).table

    # The registration created both namespaces; the Job is editor and their creating workload.
    for name in ("alpaca-connectors", "alpaca-market-data"):
        namespace = session.scalar(select(Namespace).where(Namespace.name == name))
        assert namespace.created_by_workload_uid == job.user_uid
        assert session.scalars(select(NamespaceGrant.access_level).where(
            NamespaceGrant.namespace_uid == namespace.uid)).all() == ["editor"]
    assert names(bars) == ["alpaca-connectors", "alpaca-market-data"] and names(orders) == ["alpaca-connectors"]
    assert session.query(MetaTableGrant).count() == 0  # The namespaces' roles cover the tables.

    grant(session, "alpaca-market-data", research, "data_viewer", kind="team")
    grants = GrantRepository(session)
    assert grants.table_roles(table_uids=[bars.uid, orders.uid], actor=reader) == {
        bars.uid: "data_viewer", orders.uid: None}
    assert grants.may_access_table(table_uid=bars.uid, actor=reader, action="tables.get_data")
    assert not grants.may_access_table(table_uid=orders.uid, actor=reader)
    assert [item["namespace_uid"] is not None for item in grants.contributions(table=bars, actor=reader)] == [True]

    # A market-data table added later is covered by its own declaration.
    quotes = register(job, "quotes", ["alpaca-connectors", "alpaca-market-data"]).table
    assert grants.may_access_table(table_uid=quotes.uid, actor=reader, action="tables.get_data")
    # The strongest role across a table's namespaces wins.
    grant(session, "alpaca-connectors", research, "data_writer", kind="team")
    assert grants.table_role(table=bars, actor=reader) == "data_writer"


def test_a_refused_namespace_creates_nothing(catalog):
    session, register, _names = catalog
    owner, job = actor(), actor(workload=True)
    register(owner, "taken_table", ["taken"])
    session.commit()
    with pytest.raises(CatalogAccessError) as refused:
        register(job, "bars", ["new-one", "taken", "new-two"])
    assert refused.value.detail["code"] == "namespace_access_required"
    assert refused.value.detail["namespace"] == "taken"
    # Every existing namespace is checked before a missing one is created.
    assert session.scalars(select(Namespace.name)).all() == ["taken"]


def test_registering_a_table_again_never_changes_its_namespaces(catalog):
    session, register, names = catalog
    person = actor()
    table = register(person, "positions", ["positions"]).table
    again = register(person, "positions", ["Positions", "research"])
    assert again.created is False and again.table.uid == table.uid
    assert again.namespaces_not_applied == ("research",)
    assert names(table) == ["positions"]
    assert session.scalar(select(Namespace).where(Namespace.name == "research")) is None


def test_a_migration_makes_the_declared_namespaces_follow_the_code(catalog):
    session, register, names = catalog
    job, person = actor(workload=True), actor()
    bars = register(job, "bars", ["alpaca-connectors", "alpaca-market-data"]).table
    register(person, "risk_table", ["risk-shared"])
    grant(session, "alpaca-connectors", person.user_uid, "editor")
    # A person adds the table to a namespace the application's code knows nothing about.
    assert change_table_namespaces(session, person, bars, add=["Risk-Shared"]) == {
        "added": ["risk-shared"], "removed": []}

    # The code now declares a new subset and drops an old one.
    changed = reconcile_declared_namespaces(session, job, bars, ["alpaca-connectors", "alpaca-reference"])
    assert changed == {"added": ["alpaca-reference"], "removed": ["alpaca-market-data"]}
    assert names(bars, "declared") == ["alpaca-connectors", "alpaca-reference"]
    assert names(bars, "manual") == ["risk-shared"]  # No registration removes a manual membership.
    created = session.scalar(select(Namespace).where(Namespace.name == "alpaca-reference"))
    assert created.created_by_workload_uid == job.user_uid

    # Unchanged code changes nothing.
    assert reconcile_declared_namespaces(session, job, bars, ["alpaca-reference", "alpaca-connectors"]) == {
        "added": [], "removed": []}
    # Once the code declares a namespace a person added, the code owns that membership.
    grant(session, "risk-shared", job.user_uid, "editor")
    reconcile_declared_namespaces(session, job, bars, ["alpaca-connectors", "alpaca-reference", "risk-shared"])
    assert names(bars, "manual") == []

    history = [(row.reason, row.previous_access, row.new_access) for row in session.scalars(
        select(GrantAudit).where(GrantAudit.target_kind == "table", GrantAudit.target_uid == bars.uid,
                                 GrantAudit.principal_kind == "ns").order_by(GrantAudit.created_at, GrantAudit.uid))]
    assert sorted(history) == sorted([
        ("namespace_added", None, "manual"), ("namespace_added", None, "declared"),
        ("namespace_removed", "declared", None)])


def test_changing_namespaces_needs_the_table_and_the_namespace(catalog):
    session, register, names = catalog
    alpaca_owner, research_owner, stranger = actor(), actor(), actor()
    bars = register(alpaca_owner, "bars", ["alpaca"]).table
    register(research_owner, "notes", ["research"])

    # Adding needs tables.update on the table.
    with pytest.raises(CatalogAccessError) as refused:
        change_table_namespaces(session, research_owner, bars, add=["research"])
    assert refused.value.detail["code"] == "table_access_required"
    # And tables.create on the namespace.
    with pytest.raises(CatalogAccessError) as refused:
        change_table_namespaces(session, alpaca_owner, bars, add=["research"])
    assert refused.value.detail["code"] == "namespace_access_required"
    assert refused.value.detail["namespace"] == "research"
    # A namespace that does not exist is not created by this request.
    with pytest.raises(Exception, match="does not exist"):
        change_table_namespaces(session, alpaca_owner, bars, add=["nowhere"])

    grant(session, "research", alpaca_owner.user_uid, "editor")
    change_table_namespaces(session, alpaca_owner, bars, add=["research"])
    assert names(bars) == ["alpaca", "research"]

    # A role that comes from one namespace never takes the table out of another.
    assert GrantRepository(session).may_access_table(table_uid=bars.uid, actor=research_owner, action="tables.update")
    with pytest.raises(CatalogAccessError) as refused:
        change_table_namespaces(session, research_owner, bars, remove=["alpaca"])
    assert refused.value.detail["namespace"] == "alpaca"
    with pytest.raises(CatalogAccessError):
        change_table_namespaces(session, stranger, bars, remove=["research"])
    assert names(bars) == ["alpaca", "research"]

    assert change_table_namespaces(session, research_owner, bars, remove=["research"]) == {
        "added": [], "removed": ["research"]}
    assert not GrantRepository(session).may_access_table(table_uid=bars.uid, actor=research_owner)


def test_a_table_leaves_its_last_namespace_only_with_a_direct_owner(catalog):
    session, register, names = catalog
    owner = actor()
    bars = register(owner, "bars", ["alpaca"]).table
    session.commit()
    with pytest.raises(LastNamespaceError):
        change_table_namespaces(session, owner, bars, remove=["alpaca"])
    session.rollback()
    assert names(bars) == ["alpaca"]

    GrantRepository(session).set_table_grant(
        table_uid=bars.uid, principal_kind="user", principal_uid=owner.user_uid, role="owner")
    change_table_namespaces(session, owner, bars, remove=["alpaca"])
    assert names(bars) == []
    assert GrantRepository(session).may_access_table(table_uid=bars.uid, actor=owner, action="tables.set_access")
