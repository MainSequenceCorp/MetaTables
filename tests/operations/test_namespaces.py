"""A namespace is a database schema, and a table is in one (ADR 0042)."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogAccessError, CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.runtime_data_sources import (
    ConnectionSettings,
    RuntimeDataSource,
)
from metatables.api.backend.operations import namespaces
from metatables.api.backend.operations.register_catalog import register_catalog_entry
from metatables.api.backend.persistence.models import Base, DataSource, MetaTable, Namespace


def actor(*, workload=False):
    return TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(),
                             check_workload=lambda: workload)


class Schemas:
    """An engine whose namespaces are schemas, over a SQLite catalog that has none."""

    namespaces_are_schemas = schema_case_sensitive = True
    default_schema = "public"

    def __init__(self, *, transactional=True, existing=("public",)):
        self.transactional_ddl, self.existing, self.created = transactional, set(existing), []
        self.fail, self.empty = None, True

    def registration_schema(self, source, schema):
        return schema or "public"

    external_schema = registration_schema

    def container_is_empty(self, connection, name):
        return self.empty

    def container_exists(self, connection, name):
        return name in self.existing

    def create_container(self, connection, name):
        if self.fail:
            raise self.fail
        self.existing.add(name)
        self.created.append(name)


@pytest.fixture
def session(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def schemas(monkeypatch):
    catalog = Schemas()
    monkeypatch.setattr(namespaces, "_catalog", lambda session: catalog)
    return catalog


SOURCE = RuntimeDataSource(
    uid=uuid4(), class_type="sqlite", status="AVAILABLE", storage_access_mode="read_write",
    connection=ConnectionSettings(
        host="", port=0, database_name="unused", database_user="", password=None, ssl_mode="disable",
        default_schema="public", default_charset=None, connection_timezone=None, tls_ca_certificate=None,
        tls_client_certificate=None, tls_client_key=None))


def register(session, caller, name, namespace=None, *, schema=None, external=False):
    mode = "external_registered" if external else "platform_managed"
    return register_catalog_entry(
        session=session, actor=caller, source=SOURCE, time_indexed=False, allow_new=True,
        payload={"data_source_uid": str(SOURCE.uid), "management_mode": mode, "physical_table_name": name,
                 "identifier": f"{namespace}.{name}.{external}", "namespace": namespace,
                 **({"physical_schema": schema} if schema else {}),
                 "table_contract": {"physical": {}, "columns": [
                     {"name": "id", "data_type": "string", "primary_key": True}]}})


def admit(session, caller, name, **options):
    return namespaces.admit_namespace(session, caller, source_uid=SOURCE.uid, name=name, **options)[1]


# SQLite: the namespace is part of the table's name.

def test_on_sqlite_the_same_table_name_is_used_in_two_namespaces(session):
    person = actor()
    ledger = register(session, person, "order", "ledger", schema="ledger").table
    sales = register(session, person, "order", "sales", schema="sales").table
    loose = register(session, person, "order").table
    assert [(t.physical_schema, t.physical_table_name) for t in (ledger, sales, loose)] == [
        ("public", "ledger__order"), ("public", "sales__order"), ("public", "order")]
    names = {n.uid: (n.name, n.container) for n in session.scalars(select(Namespace))}
    assert names == {ledger.namespace_uid: ("ledger", "none"), sales.namespace_uid: ("sales", "none")}
    assert loose.namespace_uid is None


def test_registering_again_by_either_name_finds_the_same_table(session):
    person = actor()
    first = register(session, person, "account", "ledger", schema="ledger").table
    for name, schema in (("account", "ledger"), ("account", None), ("ledger__account", "public")):
        again = register(session, person, name, "Ledger", schema=schema)
        assert again.created is False and again.table.uid == first.uid


def test_a_namespaces_older_table_is_not_created_again_empty(session):
    person = actor()
    table = register(session, person, "account", "ledger").table
    table.physical_table_name = "account"
    session.flush()
    with pytest.raises(CatalogInvariantError, match="1 tables whose names do not begin with 'ledger__'"):
        register(session, person, "posting", "ledger")


def test_a_schema_that_is_not_the_namespace_is_refused(session):
    person = actor()
    with pytest.raises(CatalogInvariantError, match="its schema is 'ledger', not 'sales'"):
        register(session, person, "account", "ledger", schema="sales")
    with pytest.raises(CatalogInvariantError, match="only through namespace 'sales'"):
        register(session, person, "account", schema="sales")
    assert session.query(Namespace).count() == session.query(MetaTable).count() == 0


@pytest.mark.parametrize("name", ["public", "metatables", "pg_ledger", "9ledger", "...", "x" * 64])
def test_a_name_that_cannot_be_a_schema_everywhere_is_refused(session, name):
    with pytest.raises(CatalogInvariantError):
        register(session, actor(), "account", name)
    assert session.query(Namespace).count() == 0


@pytest.mark.parametrize(("declared", "name"), [
    ("erp-base", "erp_base"), (" Ledger ", "ledger"), ("a__b", "a_b"), ("ledger_", "ledger"), ("Prices.Equities", "prices_equities")])
def test_a_declared_name_is_cleaned_into_a_schemas_name(session, declared, name):
    register(session, actor(), "account", declared)
    assert session.scalar(select(Namespace.name)) == name
    assert session.scalar(select(MetaTable.physical_table_name)) == f"{name}__account"


# Engines with schemas.

def test_a_new_namespace_gets_its_schema_once(session, schemas):
    job = actor(workload=True)
    first = admit(session, job, "ledger")
    assert schemas.created == ["ledger"] and first.container == "managed"
    assert admit(session, job, "ledger").uid == first.uid and schemas.created == ["ledger"]


def test_a_refused_caller_creates_no_schema(session, schemas):
    admit(session, actor(), "ledger")
    with pytest.raises(CatalogAccessError):
        admit(session, actor(workload=True), "ledger")
    assert schemas.created == ["ledger"]


def test_a_schema_metatables_did_not_create_is_never_taken_over(session, schemas):
    schemas.existing.add("billing")
    with pytest.raises(CatalogInvariantError, match="did not create"):
        admit(session, actor(), "billing")
    assert schemas.created == [] and session.query(Namespace).count() == 0


def test_an_external_schema_is_recorded_and_takes_no_managed_tables(session, schemas):
    schemas.existing.add("billing")
    person = actor()
    assert admit(session, person, "billing", external=True).container == "external"
    with pytest.raises(CatalogInvariantError, match="cannot create tables in it"):
        admit(session, person, "billing")
    assert schemas.created == []


def test_a_namespace_from_before_schemas_keeps_its_tables_where_they_are(session, schemas):
    """Its application would find none of them in a new schema, and create them again, empty."""
    person = actor()
    old = Namespace(data_source_uid=SOURCE.uid, name="ledger")
    session.add(old)
    session.flush()
    namespaces.GrantRepository(session).set_namespace_grant(
        namespace_uid=old.uid, principal_kind="user", principal_uid=person.user_uid, role="owner")
    session.add(MetaTable(
        data_source_uid=SOURCE.uid, namespace_uid=old.uid, physical_schema="public",
        physical_table_name="ledger__account", kind="relational", management_mode="external_registered",
        schema_management_mode="external_registered", provisioning_status="active"))
    session.flush()
    with pytest.raises(CatalogInvariantError, match="has 1 tables outside schema 'ledger'"):
        admit(session, person, "ledger")
    assert schemas.created == []


def test_mysql_completes_a_database_whose_creation_was_interrupted(session, monkeypatch):
    """Creating a database commits, so what is being created is recorded first."""
    catalog = Schemas(transactional=False)
    monkeypatch.setattr(namespaces, "_catalog", lambda session: catalog)
    job = actor(workload=True)
    catalog.fail = ConnectionError("the server went away")
    with pytest.raises(ConnectionError):
        admit(session, job, "ledger")
    session.rollback()
    assert session.scalar(select(Namespace.container)) == "creating"
    # The server did create it before it went away: the record says it is ours.
    catalog.fail, catalog.existing = None, {"public", "ledger"}
    # With tables in it, it is not what that attempt made: another application took the name.
    catalog.empty = False
    with pytest.raises(CatalogInvariantError, match="did not create"):
        admit(session, job, "ledger")
    session.rollback()
    catalog.empty = True
    assert admit(session, job, "ledger").container == "managed"
    assert catalog.created == ["ledger"]


def test_a_login_that_may_not_create_schemas_is_said_so(session, schemas):
    """On SQL Server this is a programming error, which no route would answer."""
    schemas.fail = ProgrammingError("CREATE SCHEMA", None, Exception("permission denied"))
    with pytest.raises(CatalogInvariantError, match="login must be allowed to create schemas"):
        admit(session, actor(), "ledger")


def test_only_the_runtime_database_gets_a_namespace_ahead_of_its_tables(session, monkeypatch):
    """Creating one commits on MySQL, so a request for a wrong DataSource would leave it behind."""
    monkeypatch.setattr(namespaces, "_catalog", lambda session: Schemas(transactional=False))
    session.add(DataSource(uid=SOURCE.uid, created_by_user_uid=uuid4(), display_name="Runtime", class_type="mysql",
                           configuration={}, is_default=True, is_runtime=True))
    session.flush()
    namespaces.prepare_namespace(session, actor(), source_uid=uuid4(), name="ledger")
    assert session.query(Namespace).count() == 0
    namespaces.prepare_namespace(session, actor(), source_uid=SOURCE.uid, name="ledger")
    assert session.scalar(select(Namespace.container)) == "managed"


def test_another_spelling_of_a_schema_is_not_another_namespace(session, schemas):
    """SQL Server ignores case and trailing blanks: ``LEDGER`` would give access to ``ledger``."""
    admit(session, actor(), "ledger")
    schemas.schema_case_sensitive = False
    for name in ("LEDGER", "ledger "):
        with pytest.raises(CatalogInvariantError, match="is namespace 'ledger'"):
            admit(session, actor(), name, external=True)
    schemas.schema_case_sensitive = True
    assert admit(session, actor(), "LEDGER", external=True).container == "external"


def relation(catalog, **values):
    return namespaces.managed_relation(
        catalog, SimpleNamespace(connection=SOURCE.connection), **{"namespace": None, "schema": None, **values})


def test_with_schemas_a_table_keeps_its_own_name():
    catalog = Schemas()
    assert relation(catalog, namespace="ledger", table="account") == ("ledger", "account")
    assert relation(catalog, namespace="ledger", schema="ledger", table="account") == ("ledger", "account")
    assert relation(catalog, table="account") == ("public", "account")
    # The old names never stand in for a schema's table.
    with pytest.raises(CatalogInvariantError):
        relation(catalog, namespace="ledger", schema="public", table="ledger__account")


def test_an_external_tables_namespace_is_the_schema_it_is_in():
    def namespace(catalog, declared, schema, table="invoice"):
        return namespaces.external_namespace(catalog, SOURCE, declared=declared, schema=schema, table=table)

    schemas, sqlite = Schemas(), SimpleNamespace(namespaces_are_schemas=False)
    assert namespace(schemas, None, "Billing") == namespace(schemas, "Billing", "Billing") == "Billing"
    with pytest.raises(CatalogInvariantError, match="'Billing', not 'crm'"):
        namespace(schemas, "crm", "Billing")
    assert namespace(sqlite, None, "public") is None
    assert namespace(sqlite, "billing", "public", "billing__invoice") == "billing"
    with pytest.raises(CatalogInvariantError, match="named billing__"):
        namespace(sqlite, "billing", "public")


def test_on_mysql_an_external_table_is_in_the_data_sources_own_database():
    """The login can grant access to every database on the server, also the server's own."""
    from metatables.api.backend.backends.contracts import PhysicalTableError
    from metatables.api.backend.backends.hosted import MySQLCatalog

    catalog, source = MySQLCatalog(), SimpleNamespace(connection=SimpleNamespace(database_name="runtime"))
    assert catalog.external_schema(source, None) == catalog.external_schema(source, "runtime") == "runtime"
    for database in ("mysql", "performance_schema", "other_environment", "ledger"):
        with pytest.raises(PhysicalTableError, match="physical_schema_outside_runtime"):
            catalog.external_schema(source, database)


@pytest.mark.parametrize(("schema", "table"), [
    ("dbo", "credential "), ("dbo ", "credential"), ("mysql", "user"), ("performance_schema", "accounts")])
def test_the_catalogs_and_the_servers_tables_are_protected_however_they_are_written(schema, table):
    from metatables.api.backend.backends.relation_tables import protected

    assert protected(schema, table, "dbo")


def test_repeating_an_interrupted_creation_completes_it(session, monkeypatch):
    """On MySQL the first request leaves the namespace recorded as being created."""
    from fastapi import HTTPException

    from metatables.api.app.routes.namespaces import NamespaceCreate, create_namespace

    catalog, person = Schemas(transactional=False), actor()
    monkeypatch.setattr(namespaces, "_catalog", lambda session: catalog)
    session.add(DataSource(uid=SOURCE.uid, created_by_user_uid=uuid4(), display_name="Runtime", class_type="mysql",
                           configuration={}, is_default=True, is_runtime=True))
    session.commit()

    def create(caller):
        return create_namespace(NamespaceCreate(name="Ledger"), actor=caller, session=session)

    catalog.fail = ProgrammingError("CREATE DATABASE", None, Exception("access denied"))
    with pytest.raises(HTTPException) as refused:
        create(person)
    assert refused.value.status_code == 422 and "login must be allowed" in refused.value.detail
    catalog.fail = None
    with pytest.raises(HTTPException) as taken:
        create(actor())
    assert taken.value.status_code == 409 and catalog.created == []
    assert create(person)["name"] == "ledger" and catalog.created == ["ledger"]
    with pytest.raises(HTTPException) as again:
        create(person)
    assert again.value.status_code == 409
