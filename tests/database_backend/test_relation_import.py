"""Real-driver import/read contract, including an untouched external database."""

from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request, trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import create_app
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.backend.backends.registry import backend_for
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import LocalDataSourceClient
from metatables.api.backend.integrations.runtime_data_sources import (
    RuntimeDataSource,
    SQLiteConnectionSettings,
)
from metatables.api.backend.persistence.database import (
    catalog_session_factory,
    create_catalog_engine,
    upgrade_catalog,
)
from metatables.api.backend.persistence.models import (
    DataSource,
    MetaTable,
    MetaTableForeignKey,
    MetaTableGrant,
    NamespaceGrant,
    SQLSecurityState,
)


@pytest.fixture
def relations(request, engine, source):
    schema = None if source.class_type == "sqlite" else source.connection.default_schema
    metadata = sa.MetaData()
    customers = sa.Table(
        "customers",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(40)),
        schema=schema,
    )
    orders = sa.Table(
        "Order Details",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("customer_id", sa.Integer, sa.ForeignKey(customers.c.id)),
        sa.Column("amount", sa.Numeric(12, 2)),
        schema=schema,
    )
    hierarchy = None
    if getattr(request, "param", None) == "self_referencing":
        hierarchy = sa.Table(
            "hierarchy", metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("code", sa.String(20), unique=True),
            sa.Column("parent_code", sa.String(20)),
            schema=schema,
        )
        hierarchy.append_constraint(sa.ForeignKeyConstraint(
            [hierarchy.c.parent_code], [hierarchy.c.code], name="hierarchy_parent_fk",
        ))
    with engine.begin() as conn:
        metadata.create_all(conn)
        conn.execute(customers.insert(), [dict(id=1, name="Alice"), dict(id=2, name="Bob")])
        conn.execute(
            orders.insert(),
            [dict(id=1, customer_id=1, amount=12.5), dict(id=2, customer_id=2, amount=20)],
        )
        if hierarchy is not None:
            conn.execute(hierarchy.insert(), dict(id=1, code="root"))
        preparer = conn.dialect.identifier_preparer
        qualified = preparer.format_table(customers)
        view = (preparer.quote(schema) + "." if schema else "") + "customer_view"
        conn.exec_driver_sql(f"CREATE VIEW {view} AS SELECT id, name FROM {qualified} WHERE id=1")
    return metadata


@pytest.fixture(params=["configured_read_only", "database_read_only"])
def external_credentials(request, engine, source, relations):
    if request.param == "configured_read_only" or source.class_type == "sqlite":
        yield replace(source, storage_access_mode="read_only")
        return
    user = "reader_" + uuid4().hex[:12]
    password = "Test-Only-Reader-482!"
    schema = source.connection.default_schema
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        quote = c.dialect.identifier_preparer.quote
        if source.class_type in {"postgresql", "timescale_db"}:
            c.exec_driver_sql(f"CREATE ROLE {user} LOGIN PASSWORD '{password}'")
            c.exec_driver_sql(f"GRANT USAGE ON SCHEMA {quote(schema)} TO {user}")
            c.exec_driver_sql(f"GRANT SELECT ON ALL TABLES IN SCHEMA {quote(schema)} TO {user}")
        elif source.class_type == "mysql":
            c.exec_driver_sql(f"CREATE USER '{user}'@'%%' IDENTIFIED BY '{password}'")
            c.exec_driver_sql(f"GRANT SELECT, SHOW VIEW ON {quote(schema)}.* TO '{user}'@'%%'")
        else:
            c.exec_driver_sql(f"CREATE LOGIN {user} WITH PASSWORD='{password}'")
            c.exec_driver_sql(f"CREATE USER {user} FOR LOGIN {user}")
            c.exec_driver_sql(f"GRANT SELECT, VIEW DEFINITION TO {user}")
    try:
        yield replace(
            source,
            storage_access_mode="read_only",
            connection=replace(source.connection, database_user=user, password=password),
        )
    finally:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
            if source.class_type in {"postgresql", "timescale_db"}:
                c.exec_driver_sql(f"DROP OWNED BY {user}")
                c.exec_driver_sql(f"DROP ROLE {user}")
            elif source.class_type == "mysql":
                c.exec_driver_sql(f"DROP USER '{user}'@'%%'")
            else:
                c.exec_driver_sql(f"DROP USER {user}")
                c.exec_driver_sql(f"DROP LOGIN {user}")


@pytest.fixture
def external_api(engine, source, relations, external_credentials, tmp_path):
    path = tmp_path / "catalog.sqlite"
    catalog_engine = create_catalog_engine(f"sqlite:///{path}", allow_sqlite=True)
    upgrade_catalog(catalog_engine)
    factory = catalog_session_factory(catalog_engine)
    actor = TrustedActorFacts(uuid4(), True, frozenset(), True)
    runtime_source = RuntimeDataSource(
        uid=uuid4(),
        class_type="sqlite",
        status="AVAILABLE",
        storage_access_mode="read_write",
        connection=SQLiteConnectionSettings(path),
    )
    selected = external_credentials
    with factory() as session:
        session.add_all(
            [
                DataSource(
                    uid=runtime_source.uid,
                    created_by_user_uid=actor.user_uid,
                    display_name="runtime",
                    class_type="sqlite",
                    configuration={},
                    is_runtime=True,
                    is_default=True,
                ),
                DataSource(
                    uid=source.uid,
                    created_by_user_uid=actor.user_uid,
                    display_name="external",
                    class_type=source.class_type,
                    configuration={},
                    storage_access_mode="read_only",
                ),
            ]
        )
        session.commit()
    factory.configure(info={"sql_security_resolver": lambda: backend_for(runtime_source)})
    config = tmp_path / "configuration.yaml"
    config.write_text("local_mode_available: false\n")
    app = create_app(RuntimeConfig(local_mode=False, configuration_path=config))

    def sessions():
        with factory() as session:
            yield session

    app.dependency_overrides[catalog_session] = sessions
    app.dependency_overrides[trusted_actor_facts] = lambda: actor
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=actor.user_uid, is_admin=True
    )
    app.dependency_overrides[data_source_provider] = lambda: LocalDataSourceClient(
        {source.uid: selected}
    )
    statements = []

    def audit(connection, cursor, statement, parameters, context, many):
        from urllib.parse import unquote

        database = connection.engine.url.database
        if connection.dialect.name == "sqlite":
            database = unquote(database.removeprefix("file:"))
        if (
            connection.engine is not engine
            and database == engine.url.database
            and connection.dialect.name == engine.dialect.name
        ):
            statements.append(statement)
            assert statement.lstrip().split()[0].upper() in {
                "SELECT",
                "WITH",
                "SHOW",
                "DESCRIBE",
                "PRAGMA",
                "SET",
            }, statement

    sa.event.listen(sa.Engine, "before_cursor_execute", audit)
    try:
        with TestClient(app) as client:
            yield SimpleNamespace(
                http=client, factory=factory, actor=actor, app=app, source=selected
            )
        assert statements, "The physical read audit must observe database statements"
    finally:
        sa.event.remove(sa.Engine, "before_cursor_execute", audit)
        catalog_engine.dispose()


@pytest.mark.parametrize("relations", ["self_referencing"], indirect=True)
def test_self_referencing_import_reimport_and_writer_refresh(external_api, engine, source, relations):
    api = external_api
    hierarchy = next(table for table in relations.tables.values() if table.name == "hierarchy")
    body = dict(data_source_uid=str(source.uid), relation_names=["hierarchy"],
                follow_foreign_keys=False)
    preview = api.http.post("/meta-tables/import-from-data-source/", json=body)
    assert preview.status_code == 200 and preview.json()["counts"]["would_create"] == 1
    imported = api.http.post("/meta-tables/import-from-data-source/", json={**body, "dry_run": False})
    assert imported.status_code == 200, imported.text
    assert imported.json()["committed"] and imported.json()["counts"]["created"] == 1
    uid = imported.json()["relations"][0]["meta_table_uid"]
    repeated = api.http.post("/meta-tables/import-from-data-source/", json={**body, "dry_run": False})
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["counts"]["unchanged"] == 1
    assert repeated.json()["relations"][0]["meta_table_uid"] == uid
    with engine.begin() as connection:
        name = connection.dialect.identifier_preparer.format_table(hierarchy)
        connection.exec_driver_sql(f"ALTER TABLE {name} ADD note VARCHAR(20)")
    refreshed = api.http.post(f"/meta-tables/{uid}/introspect/")
    assert refreshed.status_code == 200, refreshed.text
    assert "note" in api.http.post(f"/meta-tables/{uid}/read/", json={}).json()["columns"]
    with api.factory() as session:
        edges = list(session.scalars(sa.select(MetaTableForeignKey).where(
            MetaTableForeignKey.source_table_uid == UUID(uid),
        )))
        assert len(edges) == 1
        assert edges[0].target_table_uid == UUID(uid)
        assert edges[0].source_columns == ["parent_code"]
        assert edges[0].target_columns == ["code"]
        assert not session.get(SQLSecurityState, 1).ready


def test_discovery_lists_tables_and_views_before_import(external_api, source, monkeypatch):
    from metatables.api.backend.backends.relation_tables import RelationTables

    http = external_api.http
    with monkeypatch.context() as guard:
        guard.setattr(RelationTables, "introspect_relations", lambda *a, **kw: pytest.fail(
            "Listing names must not reflect columns or plan imports"
        ))
        response = http.get(f"/data-sources/{source.uid}/relations/")
    assert response.status_code == 200, response.text
    rows = response.json()["relations"]
    assert [(row["name"], row["relation_kind"]) for row in rows] == [
        ("customer_view", "view"), ("customers", "table"), ("Order Details", "table"),
    ]
    assert all(row["importable"] and row["meta_table_uid"] is None for row in rows)
    with external_api.factory() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(MetaTable)) == 0
        assert not session.get(SQLSecurityState, 1).ready

    # Choosing one FK-bearing table must not silently import its referenced table.
    imported = http.post("/meta-tables/import-from-data-source/", json=dict(
        data_source_uid=str(source.uid), relation_names=["Order Details"],
        follow_foreign_keys=False, dry_run=False,
    ))
    assert imported.status_code == 200, imported.text
    assert imported.json()["committed"]
    assert imported.json()["counts"]["created"] == 1
    assert [row["name"] for row in imported.json()["relations"]] == ["Order Details"]
    rows = http.get(f"/data-sources/{source.uid}/relations/").json()["relations"]
    selected = next(row for row in rows if row["name"] == "Order Details")
    assert selected["meta_table_uid"] == imported.json()["relations"][0]["meta_table_uid"]
    assert selected["importable"]
    assert next(row for row in rows if row["name"] == "customers")["meta_table_uid"] is None

    external_api.app.dependency_overrides[trusted_actor_facts] = lambda: replace(
        external_api.actor, is_admin=False
    )
    assert http.get(f"/data-sources/{source.uid}/relations/").status_code == 403


def test_discovery_does_not_apply_the_import_batch_limit(external_api, source, monkeypatch):
    from metatables.api.backend.backends.relation_tables import RelationTables

    discover = RelationTables.discover_relations

    def large_catalog(self, **kwargs):
        schema, names = discover(self, **kwargs)
        return schema, names | {f"table_{index:04}": "table" for index in range(250)}

    monkeypatch.setattr(RelationTables, "discover_relations", large_catalog)
    response = external_api.http.get(f"/data-sources/{source.uid}/relations/")
    assert response.status_code == 200, response.text
    assert len(response.json()["relations"]) == 253


def test_external_import_preview_read_refresh_and_unregistration(external_api, engine, source):
    http = external_api.http
    body = dict(data_source_uid=str(source.uid), relation_names=["Order Details", "customer_view"])
    preview = http.post("/meta-tables/import-from-data-source/", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["counts"]["would_create"] == 3, preview.text
    with external_api.factory() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(MetaTable)) == 0
        assert not session.get(SQLSecurityState, 1).ready
    response = http.post("/meta-tables/import-from-data-source/", json={**body, "dry_run": False})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["committed"] and result["counts"]["created"] == 3, result
    uids = {r["name"]: r["meta_table_uid"] for r in result["relations"]}
    rows = http.post(f"/meta-tables/{uids['customer_view']}/read/", json={})
    assert rows.status_code == 200, rows.text
    assert rows.json()["rows"] == [{"id": 1, "name": "Alice"}]
    rows = http.post(
        f"/meta-tables/{uids['Order Details']}/read/",
        json={"filters": [{"column": "customer_id", "value": 2}], "limit": 1},
    )
    assert rows.status_code == 200, rows.text
    assert rows.json()["rows"][0]["amount"] == 20
    again = http.post("/meta-tables/import-from-data-source/", json={**body, "dry_run": False})
    assert again.json()["counts"]["unchanged"] == 3, again.text
    assert {r["name"]: r["meta_table_uid"] for r in again.json()["relations"]} == uids
    with external_api.factory() as session:
        assert not session.get(SQLSecurityState, 1).ready
    for name in ["Order Details", "customer_view", "customers"]:
        removed = http.delete(f"/meta-tables/{uids[name]}/")
        assert removed.status_code == 204, removed.text
    with engine.connect() as connection:
        schema = None if source.class_type == "sqlite" else source.connection.default_schema
        assert set(sa.inspect(connection).get_table_names(schema=schema)) == {
            "customers",
            "Order Details",
        }
        assert sa.inspect(connection).get_view_names(schema=schema) == ["customer_view"]


def test_strict_failure_and_revocation(external_api, source):
    http = external_api.http
    body = dict(
        data_source_uid=str(source.uid), relation_names=["customers", "missing"], dry_run=False
    )
    result = http.post("/meta-tables/import-from-data-source/", json=body)
    assert result.status_code == 200, result.text
    assert not result.json()["committed"]
    with external_api.factory() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(MetaTable)) == 0
    result = http.post("/meta-tables/import-from-data-source/", json={**body, "strict": False})
    assert result.json()["committed"], result.text
    uid = next(r["meta_table_uid"] for r in result.json()["relations"] if r["name"] == "customers")
    assert (
        http.post(f"/meta-tables/{uid}/read/", json={"columns": ["name; DELETE"]}).status_code
        == 422
    )
    assert (
        http.post(f"/meta-tables/{uid}/read/", json={"sql": "DELETE FROM customers"}).status_code
        == 422
    )
    with external_api.factory() as session:
        namespace_uid = session.get(MetaTable, UUID(uid)).namespace_uid
        session.execute(sa.delete(MetaTableGrant).where(MetaTableGrant.meta_table_uid == UUID(uid)))
        session.execute(sa.delete(NamespaceGrant).where(NamespaceGrant.namespace_uid == namespace_uid))
        session.commit()
    assert http.post(f"/meta-tables/{uid}/read/", json={}).status_code == 200  # Admins hold every action.
    external_api.app.dependency_overrides[trusted_actor_facts] = lambda: replace(external_api.actor, is_admin=False)
    assert http.post(f"/meta-tables/{uid}/read/", json={}).status_code == 404


def test_runtime_import_table_and_view(api_client, engine, source, relations):
    response = api_client.http.post(
        "/meta-tables/import-from-data-source/",
        json=dict(
            data_source_uid=str(source.uid),
            relation_names=["customers", "customer_view"],
            dry_run=False,
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["counts"]["created"] == 2, response.text
    uid = next(
        r["meta_table_uid"] for r in response.json()["relations"] if r["name"] == "customer_view"
    )
    result = api_client.http.post(f"/meta-tables/{uid}/read/", json={})
    assert result.status_code == 200, result.text
    assert result.json()["rows"] == [{"id": 1, "name": "Alice"}]


def test_view_only_grant_cannot_spoof_underlying_access(api_client, source, relations):
    http = api_client.http
    response = http.post(
        "/meta-tables/import-from-data-source/",
        json=dict(data_source_uid=str(source.uid), relation_names=["customer_view"], dry_run=False),
    )
    assert response.status_code == 200 and response.json()["committed"], response.text
    uid = response.json()["relations"][0]["meta_table_uid"]
    response = http.post(f"/meta-tables/{uid}/read/", json={})
    assert response.status_code == 200, response.text
    assert response.json()["rows"] == [{"id": 1, "name": "Alice"}]
    for query in (
        "SELECT * FROM customers",
        "WITH customer_view AS (SELECT * FROM customers) SELECT * FROM customer_view",
    ):
        response = http.post(
            "/meta-tables/run-query/", json=dict(data_source_uid=str(source.uid), sql=query)
        )
        assert response.status_code >= 400, response.text


def test_runtime_catalog_cannot_be_aliased_as_external(api_client, source):
    from metatables.api.backend.backends.relation_tables import RelationContext, RelationError

    with pytest.raises(RelationError, match="external_source_is_runtime_catalog"):
        backend_for(source).tables.discover_relations(
            context=RelationContext.start(), external=True
        )


def test_python_client_import_read_and_writer_refresh(
    external_api, source, engine, relations, monkeypatch
):
    from urllib.parse import urlsplit

    from metatables import MetaTable as PublicTable
    from metatables.models import base

    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setattr(PublicTable, "build_session", classmethod(lambda cls: object()))
    def request(*, r_type, url, payload=None, **kwargs):
        return external_api.http.request(
            r_type, urlsplit(url).path, json=(payload or {}).get("json"),
            params=(payload or {}).get("params"),
        )
    monkeypatch.setattr(base, "make_request", request)
    monkeypatch.setattr(base, "data_request", request)
    preview = PublicTable.import_from_data_source(source.uid, relation_names=["customers"])
    assert not preview["committed"]
    result = PublicTable.import_from_data_source(
        source.uid, relation_names=["customers"], dry_run=False
    )
    uid = result["relations"][0]["meta_table_uid"]
    public = PublicTable(
        uid=uid, physical_table_name="customers", management_mode="external_registered"
    )
    assert public.read_rows(columns=["name"], filters=[dict(column="id", value=1)])["rows"] == [
        {"name": "Alice"}
    ]
    with engine.begin() as connection:
        name = connection.dialect.identifier_preparer.format_table(
            next(table for table in relations.tables.values() if table.name == "customers")
        )
        connection.exec_driver_sql(f"ALTER TABLE {name} ADD note VARCHAR(20)")
    # New physical columns stay hidden until an authorized Writer refreshes metadata.
    assert "note" not in public.read_rows()["columns"]
    external_api.app.dependency_overrides[trusted_actor_facts] = lambda: replace(
        external_api.actor, is_admin=False
    )
    denied = external_api.http.post(
        "/meta-tables/import-from-data-source/", json=dict(data_source_uid=str(source.uid))
    )
    assert denied.status_code == 403
    refreshed = public.introspect()
    assert any(
        column["name"] == "note" for column in refreshed["introspection_snapshot"]["columns"]
    )
    assert "note" in public.read_rows()["columns"]
    with external_api.factory() as session:
        assert session.get(MetaTable, UUID(uid)).uid == UUID(uid)
        # The importer owns the namespace it created, which is the tables' schema; its tables get
        # no binding of their own. SQLite has no schemas, so there it owns the table itself.
        table_roles, namespace_roles = (
            [grant.access_level for grant in session.scalars(sa.select(model))]
            for model in (MetaTableGrant, NamespaceGrant))
        assert (table_roles, namespace_roles) == (
            (["owner"], []) if source.class_type == "sqlite" else ([], ["owner"]))
        assert not session.get(SQLSecurityState, 1).ready


def test_runtime_alias_is_denied_even_if_catalog_tables_are_hidden(
    api_client, source, relations, monkeypatch
):
    alias = replace(source, uid=uuid4(), storage_access_mode="read_only")
    with api_client.factory() as session:
        session.add(
            DataSource(
                uid=alias.uid,
                created_by_user_uid=api_client.user,
                display_name="alias",
                class_type=source.class_type,
                configuration={},
                storage_access_mode="read_only",
            )
        )
        session.commit()
    api_client.app.dependency_overrides[data_source_provider] = lambda: LocalDataSourceClient(
        {alias.uid: alias}
    )
    monkeypatch.setattr(
        backend_for(alias).descriptor.relation_adapter, "catalog_present", lambda *_: False
    )
    result = api_client.http.post(
        "/meta-tables/import-from-data-source/",
        json=dict(data_source_uid=str(alias.uid), relation_names=["customers"]),
    )
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "external_source_is_runtime_catalog"
