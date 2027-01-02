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

    events: list[dict] | None = None  # in place of an answered question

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
            events = self.events or [{"type": "step", "node": "plan"},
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


class Asleep:
    """A release behind the real SDK: a local server, and what the platform says about it.

    ``states`` are the platform's next answers, the last one repeated. ``replies`` are the
    server's: a status, or a number of seconds to hold the request before answering 200.
    """

    def __init__(self, monkeypatch):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        import mainsequence.code_repository_context as sdk
        from mainsequence.client import ResourceRelease

        self.states, self.replies, self.asked, self.served = ["ready"], [], 0, []
        self.expected, self.deployed, self.lookups = None, True, []
        self.body = {"terms": [], "data": []}
        outer, self.stopped = self, threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.served.append((self.command, self.path.split("?")[0], self.headers["Authorization"]))
                reply = outer.replies.pop(0) if outer.replies else 200
                if isinstance(reply, float):
                    outer.stopped.wait(reply)
                    reply = 200
                body = json.dumps(outer.body).encode()
                try:
                    self.send_response(reply)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the caller stopped waiting

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = answer

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.releases = [ResourceRelease(uid=f"r-{uuid4()}", name="auto_ontology", release_kind="fastapi",
                                         code_repository_branch_uid=branch, workload_user_uid=f"runs-{branch}")
                         for branch in ("another", "branch")]
        monkeypatch.setattr(sdk, "get_code_repository_context",
                            lambda: SimpleNamespace(code_repository_branch_uid="branch"))
        monkeypatch.setattr(ResourceRelease, "filter", lambda **query: self.lookups.append(query) or self.releases)
        monkeypatch.setattr(ResourceRelease, "resolve_runtime_access", self.resolve)

    def resolve(self, **_):
        self.asked += 1
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        ready = state == "ready"
        return SimpleNamespace(
            runtime_access=SimpleNamespace(state=state, can_request=ready, notice=None,
                                           retry_after_ms=100 if state == "waking" else None),
            runtime_presence=SimpleNamespace(phase="serving" if ready else "starting", wake=None),
            routing=SimpleNamespace(active_revision_uid="revision" if self.deployed else None),
            scaling=SimpleNamespace(expected_cold_start_seconds=self.expected),
            access={"mode": "token", "token": "call", "rpc_url": f"http://127.0.0.1:{self.server.server_port}/run"})

    def client(self):
        return OntologyClient(OntologySettings(release="auto_ontology"))

    def close(self):
        self.stopped.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def asleep(monkeypatch):
    release = Asleep(monkeypatch)
    yield release
    release.close()


def test_a_release_of_this_branch_is_called_through_the_platform(monkeypatch, asleep):
    from metatables.api.ontology.client import OntologyUnavailable

    monkeypatch.delenv("METATABLES_ONTOLOGY_URL", raising=False)
    monkeypatch.setenv("METATABLES_ONTOLOGY_RELEASE", "auto_ontology")
    assert OntologySettings.from_environment() == OntologySettings(release="auto_ontology")
    client = asleep.client()
    assert client.concept_names() == {} and client.concept_names() == {}
    assert asleep.served == [("GET", "/run/api/terms", "Bearer call")] * 2
    assert asleep.lookups == [{"name": "auto_ontology", "release_kind": "fastapi", "timeout": 30}]  # once
    asleep.replies = [501]
    with pytest.raises(OntologyUnavailable, match="no AI model"):
        client.ask("how many bonds?")
    asleep.releases.pop()
    with pytest.raises(OntologyUnavailable, match="0 releases named auto_ontology"):
        asleep.client().concept_names()


def test_a_call_waits_while_auto_ontology_starts(asleep):
    asleep.states = ["waking", "waking", "ready"]
    client = asleep.client()
    assert client.concept_names() == {}
    assert asleep.asked == 3 and len(asleep.served) == 1  # nothing is sent before it is ready
    assert client.concept_names() == {}
    assert asleep.asked == 3  # awake: the platform is not asked again


@pytest.mark.parametrize("first", [503, 1.0])
def test_a_read_survives_auto_ontology_falling_asleep_between_two_calls(asleep, first):
    """The platform refuses the request, or holds it while the release starts."""
    client = asleep.client()
    client.concept_names()
    asleep.served.clear()
    asleep.replies, asleep.states = [first], ["waking", "waking", "ready"]
    assert client._request("GET", "/api/terms", timeout=0.3) == {"terms": [], "data": []}
    assert len(asleep.served) == 2


def test_a_write_held_by_a_start_is_not_sent_twice(asleep):
    from metatables.api.ontology.client import OntologyStarting

    client = asleep.client()
    client.concept_names()
    asleep.served.clear()
    asleep.replies, asleep.states = [1.0], ["waking", "ready"]
    with pytest.raises(OntologyStarting):
        client._request("POST", "/api/tags", timeout=0.3, resend=False, json={"name": "a"})
    assert len(asleep.served) == 1
    assert client._request("POST", "/api/tags", resend=False, json={"name": "a"})  # the next try waits


@pytest.mark.parametrize("expected", [None, 300.0])
def test_a_search_that_cannot_wait_longer_says_when_to_ask_again(ontology_api, asleep, monkeypatch, expected):
    """At the end of its time, or at once when the platform expects a longer start."""
    from metatables.api.ontology import routes

    ontology_api.app.state.ontology_client = asleep.client()
    asleep.states, asleep.expected = ["waking"], expected
    monkeypatch.setattr(routes, "ANSWER_SECONDS", 0.5)
    for path in ("/ontology/search/?q=bond", "/ontology/terms/?q=bond", "/ontology/deep-search/?question=bonds"):
        answer = ontology_api.http.get(path)
        assert answer.status_code == 503 and answer.headers["Retry-After"] == "5"
        assert answer.json()["detail"] == {
            "code": "ontology_starting", "message": "Auto Ontology is starting. Ask again in 5 seconds."}
    assert not asleep.served
    asleep.states = ["ready"]
    assert ontology_api.http.get("/ontology/search/?q=bond").status_code == 200


SUBSCRIPTION = {"provider": "openai-codex", "model": "gpt", "credential_uid": str(uuid4())}


def test_an_admin_chooses_the_subscription_questions_use(ontology_api, asleep):
    def call(method, **kwargs):
        return ontology_api.http.request(method, "/ontology/model/", **kwargs)

    requests = [("GET", {}), ("PUT", {"json": SUBSCRIPTION}), ("DELETE", {})]
    ontology_api.app.state.ontology_client = asleep.client()
    assert [call(method, **kwargs).status_code for method, kwargs in requests] == [403] * 3
    assert not asleep.served
    ontology_api.caller["value"] = AdmittedCaller(user_uid=ontology_api.user_uid, is_admin=True)
    asleep.body = {"model": None}
    assert call("GET").json() == {"model": None, "workload_user_uid": "runs-branch"}
    saved = {**SUBSCRIPTION, "name": "team"}
    asleep.body = {"model": saved}
    assert call("PUT", json=SUBSCRIPTION).json() == {"model": saved, "workload_user_uid": "runs-branch"}
    asleep.body, asleep.replies = {"detail": "the model does not exist"}, [422]
    refused = call("PUT", json=SUBSCRIPTION)
    assert refused.status_code == 422 and refused.json()["detail"] == {
        "code": "ontology_model_refused", "message": "Not saved: the model does not exist."}
    assert call("PUT", json={**SUBSCRIPTION, "credential_uid": "secret"}).status_code == 422
    asleep.body = {"model": None}
    assert call("DELETE").json()["model"] is None
    assert [row[:2] for row in asleep.served] == [
        (method, "/run/metatables/model") for method in ("GET", "PUT", "PUT", "DELETE")]


def test_an_auto_ontology_elsewhere_has_its_own_model(ontology_api):
    ontology_api.caller["value"] = AdmittedCaller(user_uid=ontology_api.user_uid, is_admin=True)
    answer = ontology_api.http.get("/ontology/model/")
    assert answer.status_code == 409 and answer.json()["detail"]["code"] == "ontology_model_elsewhere"


@pytest.mark.parametrize("event, said", [
    ({"type": "error", "reason": "the subscription reached its usage limit"}, "reached its usage limit"),
    ({"type": "error", "message": "password=hidden"}, "the question could not be answered")])
def test_a_question_that_failed_says_why_in_this_deployments_words(ontology_api, monkeypatch, event, said):
    monkeypatch.setattr(StandIn, "events", [event])
    answer = ontology_api.http.get("/ontology/deep-search/?question=bonds")
    assert answer.status_code == 502 and said in answer.json()["detail"]["message"] and "hidden" not in answer.text


def test_an_auto_ontology_that_cannot_be_reached_is_reported(ontology_api, asleep):
    ontology_api.app.state.ontology_client = asleep.client()
    asleep.server.shutdown()
    asleep.server.server_close()
    answer = ontology_api.http.get("/ontology/search/?q=bond")
    assert answer.status_code == 502 and answer.json()["detail"]["code"] == "ontology_unavailable"


def test_an_auto_ontology_without_a_rollout_is_not_called_starting(ontology_api, asleep):
    ontology_api.app.state.ontology_client = asleep.client()
    asleep.states, asleep.deployed = ["unavailable"], False
    answer = ontology_api.http.get("/ontology/search/?q=bond")
    assert answer.status_code == 502 and "has not been deployed yet" in answer.json()["detail"]["message"]


def test_an_address_and_a_release_are_not_both_set(monkeypatch):
    monkeypatch.setenv("METATABLES_ONTOLOGY_URL", "http://127.0.0.1:3001/")
    monkeypatch.delenv("METATABLES_ONTOLOGY_RELEASE", raising=False)
    assert OntologySettings.from_environment() == OntologySettings(url="http://127.0.0.1:3001")
    monkeypatch.setenv("METATABLES_ONTOLOGY_RELEASE", "auto_ontology")
    with pytest.raises(RuntimeError, match="not both"):
        OntologySettings.from_environment()
