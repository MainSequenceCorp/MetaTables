"""A migration survives a proxy that loses the API's answers (MetaTables #189).

The proxy in front of a hosted API can drop a request the API still finishes, and answer
502 with its own HTML page. The API does all the work here; only its answer is lost.
"""

import importlib
import logging
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import requests
from mainsequence.client.exceptions import ServerError

from metatables import MetaTable
from metatables.client import transport
from metatables.migrations.runner import run_migration
from metatables.models import base
from tests.e2e.test_application_owned_migrations import author
from tests.e2e.test_application_owned_migrations import providers as providers
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PAGE = b"<html><head><title>502 Bad Gateway</title></head><body>Try again later.</body></html>"
FINALIZE = "/meta-tables/finalize-managed/"


def proxy_answer(url, *, status=502, body=PAGE, **headers):
    response = requests.Response()
    response.status_code, response.url, response._content = status, url, body
    response.headers.update({"Content-Type": "text/html" if body == PAGE else "application/json", **headers})
    response.request = requests.Request("POST", url).prepare()
    return response


@pytest.fixture
def lost_answers(monkeypatch):
    """Lose the first ``losses[route]`` answers to each POST; ``sent`` counts what the API got."""
    send, sent, losses = base.make_request, Counter(), Counter()
    monkeypatch.setattr(transport, "RESEND_DELAY", 0)

    def request(**kwargs):
        response = send(**kwargs)
        route = re.sub(r"[0-9a-f-]{36}", "{uid}", urlsplit(kwargs["url"]).path)
        if kwargs["r_type"] == "POST":
            sent[route] += 1
            if sent[route] <= losses[route]:
                assert response.ok, response.text
                return proxy_answer(kwargs["url"])
        return response

    monkeypatch.setattr(base, "make_request", request)
    return sent, losses


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_migration_survives_one_lost_answer_to_each_request(api_runtime, providers, lost_answers, caplog):
    sent, losses = lost_answers
    migration = providers[0]
    migration.branch_access = {"client_ledger": "data_viewer"}
    author(migration, autogenerate=False)
    directory = Path(importlib.import_module("client_ledger.migrations").__file__).parent
    revision = next(directory.rglob("0001_*.py"))
    revision.write_text(revision.read_text().replace(
        "    pass", '    op.create_table("item", sa.Column("id", sa.Integer, primary_key=True), schema="client_ledger")', 1))
    routes = ["/meta-tables/", "/meta-tables/filter/", "/meta-tables/{uid}/migration-connection/",
              FINALIZE, "/namespaces/branch-access/"]
    sent.clear()
    losses.update(routes)
    with caplog.at_level(logging.WARNING, logger="metatables.client.transport"):
        result = run_migration(migration)
    assert result["ok"] and result["revision"] == "0001"
    assert {route: sent[route] >= 2 for route in routes} == dict.fromkeys(routes, True)
    assert [row.provisioning_status for row in MetaTable.filter(identifier="client_ledger.item")] == ["active"]
    assert f"POST {FINALIZE} answered HTTP 502; sending it again (2 of 3)." in caplog.text


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_dropped_table_the_lost_attempt_already_removed_is_no_failure(api_runtime, providers, lost_answers):
    # The second finalization no longer finds the entry the first one deleted.
    sent, losses = lost_answers
    migration = providers[0]
    author(migration)
    run_migration(migration)
    author(migration, message="remove item", autogenerate=False)
    directory = Path(importlib.import_module("client_ledger.migrations").__file__).parent
    revision = next(directory.rglob("0002_*.py"))
    revision.write_text(
        revision.read_text().replace("    pass", '    op.drop_table("item", schema="client_ledger")', 1))
    migration.metatable_models = []
    migration.target_metadata.clear()
    sent.clear()
    losses[FINALIZE] = 1
    result = run_migration(migration)
    assert sent[FINALIZE] == 2
    assert result["ok"] and result["revision"] == "0002" and result["deleted_count"] == 1
    assert MetaTable.filter(identifier="client_ledger.item") == []


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_proxy_that_keeps_failing_is_named_without_its_page(api_runtime, providers, lost_answers):
    sent, losses = lost_answers
    migration = providers[0]
    author(migration)
    sent.clear()
    losses[FINALIZE] = 9
    with pytest.raises(ServerError) as failure:
        run_migration(migration)
    assert sent[FINALIZE] == 3
    message = str(failure.value)
    assert message.startswith("502 POST http://") and FINALIZE in message
    assert "a proxy in front of it answered" in message and "sent 3 times" in message
    assert "html" not in message.lower().replace("an html page", "")
    assert failure.value.status_code == 502


@pytest.fixture
def answers(monkeypatch):
    """Each request's answer, in order, without an API."""
    queue, sent = [], []
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setattr(base._MetaTablesBaseObjectOrm, "LOADERS", None)
    monkeypatch.setattr(base, "_with_current_metatable_code_repository_context", lambda payload: payload)
    monkeypatch.setattr(transport, "RESEND_DELAY", 0)

    def request(**kwargs):
        sent.append(kwargs["url"])
        return queue.pop(0)(kwargs["url"])

    monkeypatch.setattr(base, "make_request", request)
    return queue, sent


def test_a_finalization_that_renames_columns_is_sent_once(answers):
    # A repeat would drop what the catalog already holds under a column's new name.
    queue, sent = answers
    queue.append(proxy_answer)
    uid = str(uuid4())
    with pytest.raises(ServerError):
        MetaTable.finalize_managed(meta_table_uids=[uid], renamed_columns={uid: {"old": "new"}})
    assert len(sent) == 1


def test_an_answer_of_the_api_is_kept_when_it_stays_unavailable(answers):
    queue, sent = answers
    queue.extend([lambda url: proxy_answer(url, status=503, body=b'{"detail": "DataSource is unavailable."}')] * 3)
    with pytest.raises(ServerError, match="DataSource is unavailable."):
        MetaTable.finalize_managed(meta_table_uids=[str(uuid4())])
    assert len(sent) == 3


@pytest.mark.parametrize("status", [400, 403, 409, 500])
def test_a_refusal_or_an_error_of_the_api_is_not_sent_again(answers, status):
    queue, sent = answers
    queue.append(lambda url: proxy_answer(url, status=status, body=b'{"detail": "no"}'))
    with pytest.raises(Exception, match="no"):
        MetaTable.filter_by_body(identifier="ledger.item")
    assert len(sent) == 1


def test_a_lost_connection_is_sent_again_unless_the_request_ran_out_of_time(answers, monkeypatch):
    queue, sent = answers
    clock = [0.0]
    monkeypatch.setattr(transport, "_now", lambda: clock[0])

    def lost(seconds):
        def answer(url):
            clock[0] += seconds
            response = proxy_answer(url, status=500, body=b"connection reset")
            response.code = "expired"  # how the SDK reports a request without an answer
            return response
        return answer

    found = [lambda url: proxy_answer(url, status=200, body=b"[]")]
    queue.extend([lost(1), *found])
    assert MetaTable.filter_by_body(identifier="ledger.item", timeout=30) == [] and len(sent) == 2
    queue.extend([lost(30), *found])
    with pytest.raises(Exception, match="expired"):
        MetaTable.filter_by_body(identifier="ledger.item", timeout=30)
    assert len(sent) == 3


def test_a_resend_waits_as_long_as_the_gateway_asks(answers, monkeypatch):
    queue, _ = answers
    waits = []
    monkeypatch.setattr(transport, "_pause", waits.append)
    queue.extend([
        lambda url: proxy_answer(url, status=503, body=b'{"code": "runtime_starting"}', **{"Retry-After": "15"}),
        lambda url: proxy_answer(url, status=200, body=b"[]")])
    assert MetaTable.filter_by_body(identifier="ledger.item") == []
    assert waits == [15.0]
