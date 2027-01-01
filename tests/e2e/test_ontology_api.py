"""The /ontology/ routes against a stand-in Auto Ontology (ADR 0038)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.persistence import table_events
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.labels import LabelRepository
from metatables.api.backend.persistence.models import Base, MetaTable
from metatables.api.ontology.client import OntologyClient
from metatables.api.ontology.connector import send_descriptions
from metatables.api.ontology.settings import OntologySettings

TABLES = {
    "valmer_mx_sovereign_eod": dict(
        namespace="valmer", labels=["fixed-income", "mexico"], time_index=True, visible=True,
        description="Daily end-of-day valuations of Mexican government debt (M Bonos, Udibonos and CETES).",
        columns=[("valuation_date", "datetime", "Valuation date", "Business day the values apply to."),
                 ("isin", "string", "ISIN", "Bond identifier."),
                 ("clean_price", "float64", "Clean price", "Price excluding accrued interest."),
                 ("dirty_price", "float64", "Dirty price", "Clean price plus accrued interest.")]),
    "fx_spot": dict(
        namespace="markets", labels=["fx"], time_index=True, visible=True,
        description="Daily spot exchange rates of currencies against the US dollar.",
        columns=[("time_index", "datetime", "Observation time", "UTC close."),
                 ("currency", "string", "Currency", "ISO code."),
                 ("rate", "float64", "Rate", "Units of currency per US dollar.")]),
    "secret_bond_prices": dict(
        namespace="markets", labels=["fixed-income"], time_index=True, visible=False,
        description="Bond prices of Mexican government bonds.",
        columns=[("time_index", "datetime", "Time", "UTC."), ("bond", "string", "Bond", "Bond."),
                 ("bond_price", "float64", "Bond price", "Bond price.")]),
    "ledger_accounts": dict(
        namespace="ledger", labels=["accounting"], time_index=False, visible=True,
        description="Accounts whose balances the ledger observes.",
        columns=[("uid", "uuid", "Account UID", "Stable account identity."),
                 ("name", "string", "Name", "Account name.")]),
    "equity_closes": dict(
        namespace="markets", labels=["equities"], time_index=False, visible=True,
        description="Daily equity closes.",
        columns=[("symbol", "string", "Symbol", "Ticker."),
                 ("close_price", "float64", "Close price", "Closing price in USD.")]),
}

# What the stand-in Auto Ontology compiled: terms and the tables each represents.
TERMS = {
    "term-sovereign": dict(name="Sovereign Valuation", synonyms=["govvies", "bond prices"],
                           tables=["valmer_mx_sovereign_eod", "secret_bond_prices"]),
    "term-secret": dict(name="Restricted Bond Book", synonyms=["govvies desk"],
                        tables=["secret_bond_prices"]),
}


def seed(session, user_uid):
    catalog, grants, labels = CatalogRepository(session), GrantRepository(session), LabelRepository(session)
    source_uid, uids = uuid4(), {}
    for name, spec in TABLES.items():
        namespace, _ = catalog.get_or_create_namespace(data_source_uid=source_uid, name=spec["namespace"])
        first = spec["columns"][0][0]
        table = catalog.register_table(TableRegistration(
            data_source_uid=source_uid, physical_table_name=name, identifier=name,
            namespace_uid=namespace.uid, description=spec["description"],
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active",
            table_contract={"physical": {"table_name": name}, "columns": [
                {"name": column, "data_type": kind, "label": label, "description": text}
                for column, kind, label, text in spec["columns"]]},
            time_index=TimeIndexSpec(
                time_index_name=first, index_names=(first, spec["columns"][1][0]),
                columns_by_name={first: "datetime", spec["columns"][1][0]: "string"}, cadence="1d",
            ) if spec["time_index"] else None,
        ))
        labels.mutate_target(kind="meta_table", target_uid=table.uid, mode="replace", names=spec["labels"])
        if spec["visible"]:
            grants.set_table_grant(table_uid=table.uid, principal_kind="user", principal_uid=user_uid,
                                   role=("owner" if name == "ledger_accounts" else "data_viewer"))
        uids[name] = table.uid
    return uids


class StandIn:
    """Answers the Auto Ontology routes MetaTables calls, the way its OpenAPI describes them."""

    def __init__(self):
        self.sql = "SELECT isin, clean_price FROM valmer_mx_sovereign_eod"
        self.down = False
        self.described: dict[str, dict] = {}
        self.requests: list[tuple[str, str]] = []

    def _crumbs(self, table=None):
        crumbs = [{"name": "runtime", "type": "Database", "id": "db"},
                  {"name": "public", "type": "Schema", "id": "schema"}]
        return crumbs + ([{"name": table, "type": "Table", "id": f"table-{table}"}] if table else [])

    def _search(self, body):
        text = body["search_term"].lower()
        kinds = body.get("filters", {}).get("objects")
        items = []
        for table, spec in TABLES.items():
            if text in table or text in spec["description"].lower():
                items.append({"id": f"table-{table}", "name": table, "type": "Table",
                              "breadcrumbs": self._crumbs()})
            for column, *_rest in spec["columns"]:
                if text in column:
                    items.append({"id": f"column-{table}-{column}", "name": column, "type": "Column",
                                  "breadcrumbs": self._crumbs(table)})
        for term_id, term in TERMS.items():
            if text in term["name"].lower() or text in [s.lower() for s in term["synonyms"]]:
                items.append({"id": term_id, "name": term["name"], "type": "Term",
                              "synonyms": term["synonyms"], "breadcrumbs": []})
        if kinds:
            items = [item for item in items if item["type"] in kinds]
        return {"count": len(items), "data": items}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        assert request.headers["x-api-key"] == "token"
        if self.down:
            return httpx.Response(503)
        path = request.url.path
        if path == "/api/search/global-search":
            return httpx.Response(200, json=self._search(json.loads(request.content)))
        if path == "/api/terms":
            text = request.url.params["query"].lower()
            return httpx.Response(200, json={"total": 0, "terms": [
                {"id": term_id, "name": term["name"]} for term_id, term in TERMS.items()
                if text in term["name"].lower()]})
        if path.startswith("/api/terms/"):
            term = TERMS[path.rsplit("/", 1)[1]]
            return httpx.Response(200, json={"data": {
                "id": path.rsplit("/", 1)[1], "name": term["name"], "synonyms": term["synonyms"],
                "tables": [{"id": f"table-{t}", "name": t, "schema_id": "schema"} for t in term["tables"]]}})
        if path.startswith("/api/nodes/") and request.method == "PATCH":
            self.described[path.rsplit("/", 1)[1]] = json.loads(request.content)
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[1]})
        if path == "/api/chat/completions":
            events = [{"type": "step", "node": "plan"},
                      {"type": "result", "answer": {
                          "response": "A leaked sentence about rows.", "sql_code": self.sql,
                          "sql_response_from_db": [{"isin": "MX0MGO0000P2", "clean_price": 99.1}]}}]
            body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(404)


@pytest.fixture
def ontology_api(tmp_path, stub_source_metadata):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    user_uid = uuid4()
    with Session(engine) as session:
        uids = seed(session, user_uid)
        session.commit()

    def sessions():
        with Session(engine) as session:
            yield session

    app = create_app(RuntimeConfig(local_mode=False))
    app.dependency_overrides[catalog_session] = sessions
    caller = {"value": AdmittedCaller(user_uid=user_uid)}
    app.dependency_overrides[admit_request] = lambda: caller["value"]
    stand_in = StandIn()
    client = OntologyClient(OntologySettings(url="http://auto-ontology", token="token"),
                            transport=httpx.MockTransport(stand_in))
    try:
        with TestClient(app) as http:
            app.state.ontology_client = client
            yield SimpleNamespace(http=http, app=app, engine=engine, uids=uids, user_uid=user_uid,
                                  caller=caller, stand_in=stand_in, client=client,
                                  factory=lambda: Session(engine))
    finally:
        client.close()
        engine.dispose()


def identifiers(response):
    assert response.status_code == 200, response.text
    return [item["table"]["identifier"] for item in response.json()["results"]]


def test_a_deployment_without_auto_ontology_says_so(ontology_api):
    ontology_api.app.state.ontology_client = None

    assert ontology_api.http.get("/ontology/status/").json() == {"deployed": False}
    for path in ("/ontology/search/?q=bond", "/ontology/terms/?q=bond", "/ontology/deep-search/?question=bonds"):
        response = ontology_api.http.get(path)
        assert response.status_code == 501, path
        assert response.json()["detail"]["code"] == "ontology_not_deployed"
        assert "Auto Ontology" in response.json()["detail"]["message"]
    assert ontology_api.stand_in.requests == []


def test_search_keeps_only_tables_the_caller_may_see(ontology_api):
    assert ontology_api.http.get("/ontology/status/").json() == {"deployed": True}

    # "bond" is in the hidden table's name and in a visible table's column description.
    response = ontology_api.http.get("/ontology/search/", params={"q": "price"})

    found = identifiers(response)
    assert set(found) == {"valmer_mx_sovereign_eod", "equity_closes"}
    assert "secret_bond_prices" not in response.text
    by_name = {item["table"]["identifier"]: item for item in response.json()["results"]}
    assert by_name["valmer_mx_sovereign_eod"]["matched_columns"] == ["clean_price", "dirty_price"]
    assert by_name["equity_closes"]["matched_columns"] == ["close_price"]


def test_a_synonym_finds_the_table_its_term_represents(ontology_api):
    response = ontology_api.http.get("/ontology/search/", params={"q": "govvies"})

    assert identifiers(response) == ["valmer_mx_sovereign_eod"]
    assert response.json()["results"][0]["terms"] == [
        {"name": "Sovereign Valuation", "synonyms": ["govvies", "bond prices"]}]


def test_search_validates_its_query(ontology_api):
    assert ontology_api.http.get("/ontology/search/", params={"q": "a"}).status_code == 422
    assert ontology_api.http.get("/ontology/search/", params={"q": "bond", "limit": 0}).status_code == 422


def test_terms_list_only_visible_tables_and_hide_a_term_with_none(ontology_api):
    response = ontology_api.http.get("/ontology/terms/", params={"q": "on"})

    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert [term["name"] for term in results] == ["Sovereign Valuation"]
    assert [table["physical_table_name"] for table in results[0]["tables"]] == ["valmer_mx_sovereign_eod"]
    assert "Restricted Bond Book" not in response.text and "secret_bond_prices" not in response.text


def test_deep_search_returns_the_sql_and_its_tables_never_rows_or_prose(ontology_api):
    response = ontology_api.http.get("/ontology/deep-search/", params={"question": "latest clean prices"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["answered"] is True
    assert body["sql"] == "SELECT isin, clean_price FROM valmer_mx_sovereign_eod"
    assert [table["identifier"] for table in body["tables"]] == ["valmer_mx_sovereign_eod"]
    assert "leaked" not in response.text and "MX0MGO0000P2" not in response.text


def test_deep_search_withholds_sql_that_names_a_hidden_table(ontology_api):
    ontology_api.stand_in.sql = (
        "SELECT v.isin FROM valmer_mx_sovereign_eod v JOIN secret_bond_prices s ON s.bond = v.isin")

    body = ontology_api.http.get("/ontology/deep-search/", params={"question": "join them"}).json()

    assert body == {"question": "join them", "answered": False, "sql": None, "tables": []}


def test_an_auto_ontology_that_does_not_answer_is_reported(ontology_api):
    ontology_api.stand_in.down = True

    response = ontology_api.http.get("/ontology/search/", params={"q": "bond"})

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "ontology_unavailable"


def test_the_connector_sends_authored_descriptions(ontology_api):
    uid = ontology_api.uids["fx_spot"]
    with Session(ontology_api.engine) as session:
        sent = send_descriptions(ontology_api.client, session, uid)

    assert sent == 4
    described = ontology_api.stand_in.described
    assert described["table-fx_spot"] == {
        "description": "Daily spot exchange rates of currencies against the US dollar.",
        "description_certified": True}
    assert described["column-fx_spot-rate"]["description"] == "Units of currency per US dollar."
    # A column of another table with the same name is not touched.
    assert "column-valmer_mx_sovereign_eod-time_index" not in described


def test_a_committed_change_reports_the_table(ontology_api):
    seen = []
    table_events.subscribe(seen.append)
    try:
        with Session(ontology_api.engine) as session:
            table = session.get(MetaTable, ontology_api.uids["fx_spot"])
            table.description = "Spot rates."
            session.commit()
        with Session(ontology_api.engine) as session:
            session.get(MetaTable, ontology_api.uids["fx_spot"]).description = "Never committed."
            session.rollback()
    finally:
        table_events.unsubscribe(seen.append)

    assert seen == [frozenset({ontology_api.uids["fx_spot"]})]
