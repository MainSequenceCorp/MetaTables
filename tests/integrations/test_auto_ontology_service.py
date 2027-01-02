"""api/auto_ontology lets in this branch's APIs and Jobs only, keeps its tables in MetaTables' database, and answers
questions with a subscription the platform holds (ADR 0038).

Auto Ontology itself is installed only in the deployment image, so a stand-in takes its place.
"""

import json
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from api.auto_ontology import questions, service
from api.auto_ontology.database import LOGIN, MIGRATIONS, SCHEMA, settings_of
from metatables.api.backend.backends.postgresql_access import MANAGED_SCHEMA
from metatables.api.backend.backends.relation_tables import SYSTEM_SCHEMAS
from metatables.contracts.namespaces import RESERVED_NAMESPACES

ROOT = Path(__file__).parents[2]
BRANCH = uuid4()


@pytest.fixture
def library(monkeypatch):
    for name in ("auto_ontology", "auto_ontology.infra", "auto_ontology.server"):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    gateway, identity = ModuleType("gateway_auth"), ModuleType("identity")
    gateway.gateway_headers = lambda: {"x-auto-ontology-gateway-token": "signed"}
    identity.INTERNAL_USER_HEADER = "x-auto-ontology-user-id"
    monkeypatch.setitem(sys.modules, "auto_ontology.infra.gateway_auth", gateway)
    monkeypatch.setitem(sys.modules, "auto_ontology.server.identity", identity)


def client(caller):
    app = FastAPI()

    @app.api_route("/api/{path:path}", methods=["GET", "POST"])
    def echo(path: str, request: Request):
        return {name: request.headers.getlist(name) for name in
                ("x-auto-ontology-gateway-token", "x-auto-ontology-user-id", "authorization")}

    app.add_middleware(service.Gateway, caller=caller)
    return TestClient(app)


def test_a_request_is_signed_and_a_callers_own_signature_is_dropped(library):
    answer = client(lambda: ("api", True)).get("/api/terms", headers={
        "X-Auto-Ontology-User-Id": "someone", "x-auto-ontology-gateway-token": "forged", "authorization": "kept"})
    assert answer.json() == {"x-auto-ontology-gateway-token": ["signed"], "x-auto-ontology-user-id": ["metatables"],
                             "authorization": ["kept"]}


def test_everyone_else_is_refused_on_every_path(library):
    refused = client(lambda: ("someone", False))
    assert {refused.get(path).status_code for path in ("/api/terms", "/api/health", "/docs", "/openapi.json")} == {403}

    def unavailable():
        raise RuntimeError("platform down")

    assert client(unavailable).get("/api/terms").status_code == 503
    # Auto Ontology's own chat, which looks for a model of its own, is never reached.
    assert client(lambda: ("api", True)).post("/api/chat/sessions").status_code == 501
    assert refused.get("/metatables/model").status_code == 403


@pytest.mark.parametrize("who, allowed", [
    (dict(resource_release_uid="r"), True),
    (dict(job_uid="j"), True),
    (dict(resource_release_uid="r", agent_uid="a"), False),  # the Analyst
    (dict(resource_release_uid="r", code_repository_branch_uid=str(uuid4())), False),
    (dict(resource_release_uid="r", code_repository_branch_uid=None), False),
    (dict(identity_type="person"), False),
    (None, False),  # a person the workload cannot see
])
def test_only_this_branchs_apis_and_jobs_are_let_in(monkeypatch, who, allowed):
    import mainsequence.code_repository_context as sdk
    from mainsequence.client.models_user import User

    from metatables.api.backend.integrations import platform_principals

    uid = str(uuid4())
    user = None if who is None else SimpleNamespace(**{
        "uid": uid, "identity_type": "workload", "job_uid": None, "resource_release_uid": None, "agent_uid": None,
        "code_repository_branch_uid": str(BRANCH), **who})
    monkeypatch.setattr(User, "get_logged_user", lambda: SimpleNamespace(uid=uid))
    asked = []
    monkeypatch.setattr(platform_principals, "recorded_user", lambda of: asked.append(of) or user)
    monkeypatch.setattr(sdk, "get_code_repository_context",
                        lambda: SimpleNamespace(code_repository_branch_uid=str(BRANCH)))
    assert [service.called_by_this_branch() for _ in range(2)] == [(uid, allowed)] * 2
    assert len(asked) == (1 if allowed else 2)


CHOICE = {"provider": "openai-codex", "model": "gpt", "credential_uid": str(uuid4())}


class Platform:
    """The platform's model calls: ``replies`` are the next answers, an error to raise or a reply."""

    def __init__(self, monkeypatch):
        import mainsequence.client as sdk

        self.replies, self.calls = [], []
        monkeypatch.setattr(sdk, "InferenceClient", lambda: self)
        monkeypatch.setattr(questions, "BUSY_SECONDS", 0.01)

    def complete(self, **call):
        self.calls.append(call)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(status="completed", custom_id="team", conversation_uid="talk", error_code="",
                               output={"content": reply})

    def failure(self, code):
        from mainsequence.client import InferenceExecutionError

        return InferenceExecutionError(SimpleNamespace(
            error_code=code, status="failed", request_uid="r", conversation_uid="talk", output=None), 502)


@pytest.fixture
def platform(monkeypatch):
    return Platform(monkeypatch)


@pytest.fixture
def saved(monkeypatch):
    box = {"choice": None}
    monkeypatch.setattr(questions, "chosen", lambda: box["choice"])
    monkeypatch.setattr(questions, "choose", lambda choice: box.update(choice=choice))
    return box


def refusal():
    from mainsequence.client.exceptions import PermissionDeniedError

    return PermissionDeniedError("missing_action", response=None)


def test_a_subscription_is_saved_only_when_its_model_answered(library, platform, saved):
    api = client(lambda: ("api", True))
    assert api.get("/metatables/model").json() == {"model": None}
    platform.replies = [refusal()]
    answer = api.put("/metatables/model", json=CHOICE)
    assert answer.status_code == 422 and "does not let Auto Ontology use" in answer.json()["detail"]
    assert saved["choice"] is None
    platform.replies = [{"ok": True}]
    assert api.put("/metatables/model", json=CHOICE).json() == {"model": {**CHOICE, "name": "team"}}
    assert str(platform.calls[-1]["model_provider_credential_uid"]) == CHOICE["credential_uid"]
    platform.replies = [platform.failure("provider_http_404")]
    assert api.put("/metatables/model", json={**CHOICE, "model": "other"}).status_code == 422
    assert api.get("/metatables/model").json()["model"]["model"] == "gpt"  # the working one stays
    assert api.delete("/metatables/model").json() == {"model": None} and saved["choice"] is None


def events(answer):
    assert answer.status_code == 200 and answer.headers["content-type"].startswith("text/event-stream")
    return [json.loads(line[6:]) for line in answer.text.splitlines() if line.startswith("data: {")]


def test_a_question_is_answered_with_sql_or_a_reason(library, saved, monkeypatch):
    api, asked = client(lambda: ("api", True)), {"question": "Total per customer?"}
    unanswered = api.post("/api/chat/completions", json=asked)
    assert unanswered.status_code == 501 and "no AI model" in unanswered.json()["detail"]
    saved["choice"] = questions.Choice(**CHOICE)
    monkeypatch.setattr(questions, "write_sql", lambda question, choice: f"select '{question}'")
    assert events(api.post("/api/chat/completions", json=asked)) == [
        {"type": "result", "answer": {"sql_code": "select 'Total per customer?'"}}]

    def fails(error):
        def write_sql(question, choice):
            raise error
        monkeypatch.setattr(questions, "write_sql", write_sql)
        return events(api.post("/api/chat/completions", json=asked))

    assert fails(questions.CannotAnswer("no luck")) == [{"type": "error", "reason": "no luck"}]
    assert fails(RuntimeError("password=hidden")) == [{"type": "error"}]  # logged, not repeated


@pytest.mark.parametrize("code, words", [
    ("provider_http_429", "usage limit"), ("provider_credential_unavailable", "sign in to it again"),
    ("provider_http_403", "refused the chosen subscription"), ("provider_error", "provider_error")])
def test_a_failed_model_call_says_why(platform, code, words):
    platform.replies = [platform.failure(code)]
    with pytest.raises(questions.CannotAnswer, match=words):
        questions.complete(questions.Choice(**CHOICE), [], {}, until=time.monotonic() + 5)


def test_a_model_call_waits_for_its_turn_and_stops_in_time(platform):
    from mainsequence.client.exceptions import RateLimitError

    def busy():
        return RateLimitError("inference_capacity", response=None)

    choice = questions.Choice(**CHOICE)
    platform.replies = [busy(), busy(), {"ok": True}]
    assert questions.complete(choice, [], {}, until=time.monotonic() + 5).output["content"] == {"ok": True}
    assert len({call["idempotency_key"] for call in platform.calls}) == 1
    assert all(call["timeout"] <= 5 for call in platform.calls)
    with pytest.raises(questions.CannotAnswer, match="in time"):
        questions.complete(choice, [], {}, until=time.monotonic() + 0.5)
    assert len(platform.calls) == 3


TOOLS = [{"type": "function", "function": {"name": name, "description": f"{name} it", "parameters": {"type": "object"}}}
         for name in ("retrieve", "submit")]


def message(kind, content, *calls):
    return SimpleNamespace(type=kind, content=content, tool_calls=[{"name": n, "args": a} for n, a in calls])


def test_tools_are_called_through_text_and_a_reply_schema(platform, monkeypatch):
    messages = ModuleType("langchain_core.messages")
    messages.AIMessage = lambda content, tool_calls=(): SimpleNamespace(
        type="ai", content=content, tool_calls=list(tool_calls))
    monkeypatch.setitem(sys.modules, "langchain_core", ModuleType("langchain_core"))
    monkeypatch.setitem(sys.modules, "langchain_core.messages", messages)
    model = questions.Subscription(questions.Choice(**CHOICE), time.monotonic() + 90).bind_tools(TOOLS)
    platform.replies = [{"tool": "retrieve", "arguments": '{"query": "orders"}'}]
    reply = model.invoke([message("system", "Rules."), message("human", "How many?")])
    assert [(call["name"], call["args"]) for call in reply.tool_calls] == [("retrieve", {"query": "orders"})]
    first = platform.calls[0]
    assert "submit it" in first["messages"][0]["content"] and first["conversation_uid"] is None
    assert first["response_schema"]["properties"]["tool"]["enum"] == ["retrieve", "submit"]

    platform.replies = [{"tool": "submit", "arguments": "not json"}]
    talk = [message("system", "Rules."), message("human", "How many?"), reply, message("tool", "TABLE orders")]
    assert not model.invoke(talk).tool_calls  # Auto Ontology then asks again
    sent = platform.calls[1]
    assert sent["conversation_uid"] == "talk"
    assert [row["role"] for row in sent["messages"]] == ["system", "user", "assistant", "user"]
    assert json.loads(sent["messages"][2]["content"]) == {"tool": "retrieve", "arguments": '{"query": "orders"}'}
    assert sent["messages"][3]["content"] == "Result:\nTABLE orders"

    hurried = questions.Subscription(model.choice, time.monotonic() + 10, model.tools, model.state)
    platform.replies = [platform.failure("provider_http_429")]
    with pytest.raises(questions.CannotAnswer):
        hurried.invoke(talk)
    assert platform.calls[2]["messages"][-1]["content"] == questions.TIME_IS_UP
    assert "usage limit" in model.state["failure"]


def test_a_search_drops_common_words_and_plural_endings():
    assert questions.words_of("What is the total net value of all orders, per customer, and their companies?") == [
        "total", "net", "value", "order", "customer", "compan"]


def test_auto_ontology_still_has_what_is_replaced_in_it():
    """It is pinned to one commit. A new one can rename these, and questions would quietly fail."""
    pytest.importorskip("auto_ontology")
    source = Path(sys.modules["auto_ontology"].__file__).parent / "retrieval/text_to_sql/react"
    catalog, prompts = (source / "catalog.py").read_text(), (source / "prompts.py").read_text()
    for name in ("def _meaning_hits(", "def _uncovered_physical_hits(", "def _names_found(", "_PHYSICAL_LABELS",
                 "expand_info", "fetch_schema_ids_for_database"):
        assert name in catalog
    assert "def interactive_rules(" in prompts and "NO_QUERIES_LEFT = (" in prompts
    for file, text in (("infra/postgres.py", 'FRONTEND_SCHEMA = "frontend"'), ("vdb/__init__.py", 'VDB_SCHEMA: str = "vdb"'),
                       ("dal/session.py", '"options": "-c search_path=public"'), ("dal/session.py", "create_engine("),
                       ("dal/schema_version.py", 'text("SELECT version_num FROM public.alembic_version")')):
        assert text in (source.parents[2] / file).read_text()


def target(**changes):
    source = dict(host="db.test", port=5433, database_name="runtime", ssl_mode="verify-full",
                  tls_ca_certificate="a certificate", tls_client_certificate=None, tls_client_key=None)
    return SimpleNamespace(candidate={"class_type": changes.get("class_type", "timescale_db")}, backend=SimpleNamespace(
        source=SimpleNamespace(connection=SimpleNamespace(**source)),
        access=SimpleNamespace(password=lambda role: f"derived for {role}")))


def test_it_uses_the_database_metatables_uses_with_a_login_of_its_own():
    settings = settings_of(target())
    certificate = Path(settings.pop("PGSSLROOTCERT"))
    assert certificate.read_text() == "a certificate" and certificate.stat().st_mode & 0o777 == 0o600
    certificate.unlink()
    assert settings == {"POSTGRES_HOST": "db.test", "POSTGRES_PORT": "5433", "POSTGRES_DATABASE": "runtime",
                        "POSTGRES_USER": LOGIN, "POSTGRES_PASSWORD": f"derived for {LOGIN}", "PGSSLMODE": "verify-full"}
    for engine in ("mysql", "mssql"):
        with pytest.raises(RuntimeError, match="must be PostgreSQL"):
            settings_of(target(class_type=engine))


def test_no_namespace_can_take_its_schema():
    assert SCHEMA in RESERVED_NAMESPACES and SCHEMA in SYSTEM_SCHEMAS
    assert f"'{SCHEMA}'" in MANAGED_SCHEMA  # the security check lets callers into the schemas it covers


def test_the_deployment_prepares_the_database_then_the_service_then_fills_it():
    workflow = yaml.safe_load((ROOT / ".mainsequence/workflows/metatables-api.yaml").read_text())
    resources, steps = {row["key"]: row for row in workflow["resources"]}, workflow["execution"]["steps"]
    assert "migrate" in steps["upgrade_ontology"]["needs"]  # first MetaTables' own tables
    assert steps["deploy_ontology"]["needs"] == ["upgrade_ontology"]
    assert steps["refresh_ontology"]["needs"] == ["deploy_ontology"]
    # The MetaTables API never waits for it.
    assert not any("ontology" in need for name in ("deploy_api", "deploy_agent") for need in steps[name]["needs"])
    for key in ("upgrade-auto-ontology", "refresh-auto-ontology"):
        assert (ROOT / resources[key]["spec"]["execution_path"]).is_file()
    # There is nothing to create before a deployment: it names the one Secret MetaTables has.
    assert {row["name"] for resource in resources.values()
            for row in resource.get("access", {}).get("secrets", [])} == {"METATABLES_RUNTIME_DATABASE"}


def test_the_copied_migrations_are_one_line_of_history_and_keep_their_license():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    assert len(ScriptDirectory.from_config(Config(str(MIGRATIONS / "alembic.ini"))).get_heads()) == 1
    assert "Apache License" in (MIGRATIONS / "LICENSE").read_text()
