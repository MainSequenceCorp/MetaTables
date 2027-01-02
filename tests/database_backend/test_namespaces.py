"""Two namespaces of one application, in the database itself, on every engine (ADR 0042).

The API connects with the privileges that docs/api/data-sources.md asks for, not as the
database's administrator, as in a hosted deployment.
"""

import importlib
import io
import sys
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command

from metatables import EncryptedString
from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.backend.backends.migration_connection import migration_connection_description
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.database import (
    catalog_migration_connection,
    create_catalog_engine,
)
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import MetaTable, Namespace
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement
from metatables.migrations import alembic_config_for_provider
from metatables.migrations.scaffold import scaffold_migration_package
from metatables.models.base import _strip_client_metadata
from metatables.models.encryption import EncryptionError, Keyring, set_keyring_source

PACKAGE = "two_namespaces"
NAMESPACES = ("ledger", "sales")


def models():
    """``account`` is in both namespaces, and ``sales.invoice`` references the one in ``ledger``."""
    metadata = sa.MetaData()
    for schema in NAMESPACES:
        sa.Table("account", metadata,
                 sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
                 sa.Column("name", sa.String(40)),
                 sa.Column("token", EncryptedString(secret="TEST_KEY")), schema=schema)
    sa.Table("invoice", metadata,
             sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
             sa.Column("account_id", sa.Integer, sa.ForeignKey("ledger.account.id"), nullable=False),
             schema="sales")
    sa.Table("price", metadata,
             sa.Column("at", sa.DateTime(timezone=True), primary_key=True),
             sa.Column("symbol", sa.String(32), primary_key=True),
             sa.Column("value", sa.Float), schema="ledger")
    return metadata


LIMITED_LOGIN = {
    "postgresql": (
        "CREATE ROLE {login} LOGIN CREATEROLE PASSWORD '{password}'",
        "GRANT CREATE ON DATABASE {database} TO {login}",
        "GRANT CREATE ON SCHEMA public TO {login}",
    ),
    "mysql": (
        "CREATE USER {login}@'%%' IDENTIFIED BY '{password}'",
        "GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, DROP, INDEX, REFERENCES, TRIGGER, PROCESS, "
        "CREATE USER, CREATE ROLE, DROP ROLE ON *.* TO {login}@'%%' WITH GRANT OPTION",
        "GRANT ROLE_ADMIN, CONNECTION_ADMIN ON *.* TO {login}@'%%' WITH GRANT OPTION",
    ),
    "mssql": (
        "CREATE LOGIN {login} WITH PASSWORD = '{password}'",
        "CREATE USER {login} FOR LOGIN {login}",
        "ALTER ROLE db_owner ADD MEMBER {login}",
        "USE master",
        "GRANT ALTER ANY LOGIN, ALTER ANY CONNECTION, VIEW SERVER STATE TO {login}",
        "USE {database}",
    ),
}
LIMITED_LOGIN["timescale_db"] = LIMITED_LOGIN["postgresql"]


@pytest.fixture
def engine(engine, engine_kind):
    """The test's database, opened by a login that is not its administrator."""
    if engine_kind == "sqlite":
        yield engine
        return
    login, password = "api_" + uuid4().hex[:20], "TestOnly-Creator-92!"
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        for statement in LIMITED_LOGIN[engine_kind]:
            connection.exec_driver_sql(
                statement.format(login=login, password=password, database=engine.url.database))
        if engine.dialect.name == "postgresql" and connection.exec_driver_sql(
                "SELECT 1 FROM pg_roles WHERE rolname = 'mt_owner'").scalar():
            # Roles are the server's: an earlier test's login created this one.
            connection.exec_driver_sql(f"GRANT mt_owner TO {login} WITH ADMIN OPTION")
    limited = create_catalog_engine(engine.url.set(username=login, password=password))
    yield limited
    limited.dispose()


def container_exists(engine, name):
    with engine.connect() as connection:
        return name in sa.inspect(connection).get_schema_names()


@pytest.fixture
def keyring():
    rendered = Keyring.new("2027-01").render()
    set_keyring_source(lambda name: rendered)
    yield
    set_keyring_source(None)


@pytest.fixture
def application(api_client, engine, source, backend, tmp_path, monkeypatch, keyring):
    """Reserve the tables, apply the application's first revision, and finalize, as its runner does."""
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    root = scaffold_migration_package(
        code_repository_root=tmp_path, package=PACKAGE, module=f"{PACKAGE}.migrations",
        namespace="sales", metadata_ref=f"{PACKAGE}.models:metadata").root
    (root.parent / "__init__.py").touch()
    (root.parent / "models.py").write_text("from sqlalchemy import MetaData\nmetadata = MetaData()\n")
    importlib.invalidate_caches()
    metadata = models()
    provider = replace(importlib.import_module(f"{PACKAGE}.migrations").migration, target_metadata=metadata,
                       supported_dialects=("sqlite", "postgresql", "mysql", "mssql"))
    http, sqlite = api_client.http, source.class_type == "sqlite"

    def reserve(schema, name, columns, **options):
        response = http.post("/meta-tables/", json=[{
            "data_source_uid": str(source.uid), "management_mode": "platform_managed",
            "is_alembic_managed": True, "migration_package": PACKAGE, "migration_namespace": "sales",
            "migration_provider_key": f"{PACKAGE}:sales", "namespace": schema, "physical_schema": schema,
            "physical_table_name": name, "identifier": f"{schema}.{name}",
            "table_contract": {"physical": {}, "columns": columns}, **options}])
        assert response.status_code == 201, response.text
        return response.json()[0]["uid"]

    version = reserve("sales", provider.version_table, [
        {"name": "version_num", "data_type": "string", "primary_key": True, "nullable": False}])
    dialect = engine.dialect
    types = {sa.Integer: "int32", sa.Float: "float64", sa.DateTime: "datetime"}
    uids = {}
    for table in metadata.sorted_tables:
        columns = [{"name": column.name, "data_type": types.get(type(column.type), "string"),
                    "primary_key": column.primary_key, "nullable": column.nullable,
                    "backend_type": str(column.type.compile(dialect))} for column in table.columns]
        timed = {} if table.name != "price" else {"time_index_name": "at"}
        if timed:
            timed["table_contract"] = {
                "physical": {}, "columns": columns, "table_kind": "time_indexed",
                "time_indexed": {"time_index_name": "at", "index_names": ["at", "symbol"]}}
        uids[f"{table.schema}.{table.name}"] = reserve(
            table.schema, table.name, columns, alembic_version_meta_table_uid=version, **timed)

    described = migration_connection_description(source)

    def config():
        made = alembic_config_for_provider(provider, sqlalchemy_url=described["uri"], stdout=io.StringIO())
        made.attributes["metatables_migration_tls"] = described["tls"]
        made.attributes["metatables_default_schema"] = described["default_schema"]
        return made

    def act_as(person):
        """One of the people below, or the person who migrates the application."""
        actor = TrustedActorFacts(people[person] if person else api_client.user, True, frozenset(), person is None)
        api_client.app.dependency_overrides[trusted_actor_facts] = lambda: actor

    def finalize():
        act_as(None)
        response = http.post("/meta-tables/finalize-managed/", json={
            "meta_table_uids": list(uids.values()), "migration_provider_key": f"{PACKAGE}:sales",
            "alembic_version_meta_table_uid": version})
        assert response.status_code == 200, response.text
        return response.json()

    people = {name: uuid4() for name in (*NAMESPACES, "both", "nobody")}
    command.revision(config(), autogenerate=True, rev_id="0001")
    command.upgrade(config(), "head")
    finalize()

    with api_client.factory() as session:
        for namespace in session.scalars(sa.select(Namespace)):
            for person in (namespace.name, "both"):
                GrantRepository(session).set_namespace_grant(
                    namespace_uid=namespace.uid, principal_kind="user", principal_uid=people[person], role="editor")
        session.commit()

    def execute(person, statement, operation="insert"):
        act_as(person)
        payload = compile_sqlalchemy_statement(
            statement, operation=operation, dialect=backend.descriptor.dialect, data_source_uid=str(source.uid))
        return http.post("/meta-tables/execute-operation/",
                         json=_strip_client_metadata(payload.model_dump(mode="json", exclude_none=True)))

    def query(person, sql):
        act_as(person)
        return http.post("/meta-tables/run-query/", json={"data_source_uid": str(source.uid), "sql": sql})

    yield SimpleNamespace(
        http=http, config=config, finalize=finalize, uids=uids, tables=metadata.tables, execute=execute,
        query=query, act_as=act_as, name=lambda table: table.replace(".", "__") if sqlite else table)
    for name in [name for name in sys.modules if name.split(".")[0] == PACKAGE]:
        del sys.modules[name]


def seed(application):
    for schema in NAMESPACES:
        response = application.execute("both", application.tables[f"{schema}.account"].insert().values(
            id=1, name=f"in {schema}", token=f"secret of {schema}"))
        assert response.status_code == 200, response.text


def test_each_namespace_is_where_its_tables_are(application, api_client, engine, source, backend):
    if source.class_type != "sqlite":
        assert source.connection.database_user.startswith("api_")
        with engine.connect() as connection:
            assert not backend.access.prerequisite_problems(connection)
    with api_client.factory() as session:
        stored = {str(row.uid): (row.physical_schema, row.physical_table_name) for row in session.scalars(
            sa.select(MetaTable))}
        containers = dict(session.execute(sa.select(Namespace.name, Namespace.container)).all())
    sqlite = source.class_type == "sqlite"
    assert containers == {name: "none" if sqlite else "managed" for name in NAMESPACES}
    for name, uid in application.uids.items():
        schema, table = name.split(".")
        assert stored[uid] == (("public", f"{schema}__{table}") if sqlite else (schema, table))
        assert sa.inspect(engine).has_table(
            application.name(name) if sqlite else table, schema=None if sqlite else schema)
    # The models and the database agree, so a second revision would be empty.
    command.check(application.config())


def test_a_table_name_is_used_in_two_namespaces_and_access_follows_the_namespace(application):
    seed(application)
    ledger, sales, invoice = map(application.name, ("ledger.account", "sales.account", "sales.invoice"))
    for person, allowed, denied in (("ledger", ledger, sales), ("sales", sales, ledger)):
        response = application.query(person, f"SELECT name FROM {allowed}")
        assert response.status_code == 200, response.text
        assert response.json()["results"] == [{"name": f"in {person}"}]
        for statement in (f"SELECT name FROM {denied}",
                          f"SELECT a.name FROM {allowed} a JOIN {denied} b ON a.id = b.id",
                          f"SELECT name FROM {allowed} WHERE EXISTS (SELECT 1 FROM {denied})"):
            assert application.query(person, statement).status_code >= 400, (person, statement)
        other = application.tables["sales.account" if person == "ledger" else "ledger.account"]
        for statement, operation in ((other.insert().values(id=2, name="no"), "insert"),
                                     (other.update().values(name="no"), "update"), (other.delete(), "delete")):
            assert application.execute(person, statement, operation).status_code >= 400, (person, operation)
    both = application.query("both", f"SELECT a.name AS a, b.name AS b FROM {ledger} a JOIN {sales} b ON a.id = b.id")
    assert both.status_code == 200 and both.json()["results"] == [{"a": "in ledger", "b": "in sales"}], both.text
    for table in (ledger, sales, invoice):
        assert application.query("nobody", f"SELECT * FROM {table}").status_code >= 400


def test_a_foreign_key_reaches_into_another_namespace(application):
    """Who writes an invoice needs no access to the accounts that the database checks."""
    seed(application)
    invoice = application.tables["sales.invoice"]
    written = application.execute("sales", invoice.insert().values(id=1, account_id=1))
    assert written.status_code == 200, written.text
    assert application.execute("sales", invoice.insert().values(id=2, account_id=99)).status_code >= 400
    assert application.execute("ledger", application.tables["ledger.account"].delete(), "delete").status_code >= 400
    left = application.query("both", f"SELECT id, account_id FROM {application.name('sales.invoice')}")
    assert left.json()["results"] == [{"id": 1, "account_id": 1}]


def test_an_encrypted_value_reads_back_in_its_own_namespace(application):
    seed(application)
    for schema in NAMESPACES:
        table = application.tables[f"{schema}.account"]
        response = application.execute("both", sa.select(table.c.id, table.c.token), "select")
        assert response.status_code == 200, response.text
        envelope = response.json()["rows"][0]["token"]
        assert envelope.startswith("mt1.")
        assert table.c.token.type.process_result_value(envelope, None) == f"secret of {schema}"
        other = application.tables[f"{'sales' if schema == 'ledger' else 'ledger'}.account"]
        with pytest.raises(EncryptionError):
            other.c.token.type.process_result_value(envelope, None)


def test_a_later_revision_changes_one_of_two_tables_with_the_same_name(application, engine):
    seed(application)
    invoice = application.tables["sales.invoice"]
    assert application.execute("sales", invoice.insert().values(id=1, account_id=1)).status_code == 200
    application.tables["ledger.account"].append_column(sa.Column("note", sa.String(20)))
    command.revision(application.config(), autogenerate=True, rev_id="0002")
    command.upgrade(application.config(), "head")
    application.finalize()
    command.check(application.config())
    account = application.tables["ledger.account"]
    changed = application.execute("ledger", account.update().values(note="new"), "update")
    assert changed.status_code == 200, changed.text
    assert application.query("ledger", f"SELECT note FROM {application.name('ledger.account')}").json()[
        "results"] == [{"note": "new"}]
    assert application.query("sales", f"SELECT note FROM {application.name('sales.account')}").status_code >= 400
    assert application.execute("sales", invoice.insert().values(id=2, account_id=99)).status_code >= 400
    command.downgrade(application.config(), "-1")
    assert application.query("ledger", f"SELECT name FROM {application.name('ledger.account')}").json()[
        "results"] == [{"name": "in ledger"}]


def test_a_time_index_table_in_a_namespace(application, api_client, source):
    """On TimescaleDB it is a hypertable, and the policies find it in its schema."""
    price = application.tables["ledger.price"]
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    written = application.execute("ledger", price.insert().values(at=at, symbol="A", value=1.5))
    assert written.status_code == 200, written.text
    uid = application.uids["ledger.price"]
    read = application.http.post(f"/time-index-meta-tables/{uid}/get-data-between-dates-from-remote/", json={})
    assert read.status_code == 200 and read.json()["returned_count"] == 1, read.text
    application.act_as("sales")
    assert application.http.post(
        f"/time-index-meta-tables/{uid}/get-data-between-dates-from-remote/", json={}).status_code == 404
    if source.class_type != "timescale_db":
        return
    with api_client.factory() as session:
        GrantRepository(session).set_table_grant(
            table_uid=UUID(uid), principal_kind="user", principal_uid=api_client.user, role="owner")
        session.commit()
    application.act_as(None)
    route = f"/meta-tables/{uid}/timescale-policies/"
    response = application.http.put(route, json={"compression": {"after": "7 days"}, "retention": {"after": "3650 days"}})
    assert response.status_code == 200, response.text
    state = application.http.get(route).json()
    assert state["compression"]["job_id"] and state["retention"]["job_id"], state


def test_an_existing_or_reserved_schema_is_refused(api_client, engine, source):
    create = lambda name: api_client.http.post("/namespaces/", json={"name": name})  # noqa: E731
    assert create("metatables").status_code == 422
    if source.class_type == "sqlite":
        return
    with catalog_migration_connection(engine) as connection:
        connection.execute(sa.schema.CreateSchema("taken"))
    try:
        refused = create("taken")
        assert refused.status_code == 422, refused.text
        with api_client.factory() as session:
            assert session.scalars(sa.select(Namespace.name)).all() == []
    finally:
        with catalog_migration_connection(engine) as connection:
            connection.exec_driver_sql(
                "DROP DATABASE taken" if source.class_type == "mysql" else "DROP SCHEMA taken")


def test_a_failure_after_the_schema_is_created_leaves_nothing_or_can_be_completed(
        api_client, engine, source, backend, monkeypatch):
    if source.class_type == "sqlite":
        return
    catalog = type(backend.catalog)
    created = catalog.create_container

    def fail(self, connection, name):
        created(self, connection, name)
        raise sa.exc.OperationalError("CREATE SCHEMA", {}, Exception("the connection was lost"))

    monkeypatch.setattr(catalog, "create_container", fail)
    response = api_client.http.post("/namespaces/", json={"name": "crm"})
    assert response.status_code == 422, response.text
    mysql = source.class_type == "mysql"
    with api_client.factory() as session:
        # MySQL commits each CREATE DATABASE by itself, so its row says that it was begun.
        assert session.execute(sa.select(Namespace.name, Namespace.container)).all() == (
            [("crm", "creating")] if mysql else [])
    assert container_exists(engine, "crm") is mysql
    monkeypatch.undo()
    response = api_client.http.post("/namespaces/", json={"name": "crm"})
    assert response.status_code == 201, response.text
    with api_client.factory() as session:
        assert session.execute(sa.select(Namespace.name, Namespace.container)).all() == [("crm", "managed")]
    assert container_exists(engine, "crm")
