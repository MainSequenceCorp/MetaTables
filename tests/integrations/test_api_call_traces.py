"""A client call to the hosted API is a span of the caller's trace (ADR 0033)."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests
from mainsequence import logconf
from mainsequence.client.utils import make_request
from opentelemetry import baggage, context, trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from metatables.client.endpoint import ApiEndpoint
from metatables.client.transport import data_request, release_session

RELEASE_UID = "0ce33c15-e3b1-4677-a66e-70460b89198f"
TABLE_UID = "9d81d63f-b8c9-404d-9f1a-5f2ad29dbf16"
CALLER_TRACE = "0af7651916cd43dd8448eb211c80319c"
CALLER_SPAN = "b7ad6b7169203331"


class Recorder:
    """Stands in for the SDK's logger and keeps its dependency-call events."""

    def __init__(self):
        self.events = []

    def info(self, event, **fields):
        self.events.append((event, fields))

    warning = info

    def __getattr__(self, name):
        return lambda *args, **kwargs: None

    def calls(self):
        return [(event, fields) for event, fields in self.events if event.startswith("dependency.call.")]


@pytest.fixture
def events(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(logconf, "logger", recorder)
    return recorder


def _grant(monkeypatch, url):
    from mainsequence.client import ResourceRelease, release_runtime_cache

    release_runtime_cache.forget(RELEASE_UID)
    access = SimpleNamespace(
        resource_release_uid=RELEASE_UID, release_kind="fastapi",
        routing=SimpleNamespace(state="routable", active_revision_uid="revision"),
        runtime_presence=SimpleNamespace(phase="serving"),
        runtime_access=SimpleNamespace(state="ready", can_request=True, retry_after_ms=None),
        access={"mode": "token", "rpc_url": url, "token": "test-token"},
    )
    monkeypatch.setattr(ResourceRelease, "resolve_runtime_access", lambda self, **kw: access)


@pytest.fixture
def api(monkeypatch):
    """A local HTTP/1.1 server standing in for the API's release; answers are queued statuses."""
    received, statuses = [], []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def answer(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            received.append({name.lower(): value for name, value in self.headers.items()})
            body = b'{"ok": true}'
            self.send_response(statuses.pop(0) if statuses else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _grant(monkeypatch, f"http://127.0.0.1:{server.server_port}/api")
        yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}/api", received=received,
                              statuses=statuses)
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def caller():
    """The span of the request or run making the call, with the caller's baggage."""
    span = SpanContext(int(CALLER_TRACE, 16), int(CALLER_SPAN, 16), is_remote=True,
                       trace_flags=TraceFlags(TraceFlags.SAMPLED))
    current = baggage.set_baggage("caller", "markets", context=trace.set_span_in_context(NonRecordingSpan(span)))
    token = context.attach(current)
    yield
    context.detach(token)


def sent_span(headers):
    version, trace_id, span_id, flags = headers["traceparent"].split("-")
    return trace_id, span_id


def test_a_resource_call_is_a_span_of_the_callers_trace(api, caller, events):
    endpoint = ApiEndpoint(api.url, RELEASE_UID)
    response = make_request(s=release_session(endpoint), loaders=None, r_type="GET",
                            url=f"{api.url}/time-index-meta-tables/{TABLE_UID}/?full=true")

    assert response.status_code == 200
    [headers] = api.received
    assert headers["authorization"] == "Bearer test-token"
    assert int(headers["mainsequence-request-timeout-ms"]) > 0
    [(event, line)] = events.calls()
    assert event == "dependency.call.completed"
    assert sent_span(headers) == (CALLER_TRACE, line["span_id"])
    assert line["span_id"] != CALLER_SPAN
    assert "caller=markets" in headers["baggage"].split(",")
    assert {key: line[key] for key in ("trace_id", "parent_span_id", "dependency_type", "dependency_name",
                                       "http_method", "route", "status_code", "outcome")} == {
        "trace_id": CALLER_TRACE, "parent_span_id": CALLER_SPAN, "dependency_type": "release",
        "dependency_name": RELEASE_UID, "http_method": "GET", "route": "/time-index-meta-tables/{uid}/",
        "status_code": 200, "outcome": "success",
    }


def test_each_attempt_of_a_data_call_is_its_own_span(api, caller, events):
    api.statuses.append(502)
    endpoint = ApiEndpoint(api.url, RELEASE_UID)
    response = data_request(s=release_session(endpoint), loaders=None, r_type="POST",
                            url=f"{api.url}/time-index-meta-tables/{TABLE_UID}/read/",
                            payload={"json": {"limit": 1}}, retry_safe=True)

    assert response.status_code == 200
    lines = [line for _, line in events.calls()]
    assert [(line["status_code"], line["outcome"]) for line in lines] == [(502, "failed"), (200, "success")]
    assert [sent_span(headers) for headers in api.received] == [(CALLER_TRACE, line["span_id"]) for line in lines]
    assert len({line["span_id"] for line in lines}) == 2
    assert {line["route"] for line in lines} == {"/time-index-meta-tables/{uid}/read/"}
    assert all(line["parent_span_id"] == CALLER_SPAN for line in lines)


def test_a_call_outside_any_trace_starts_one(api, events):
    make_request(s=release_session(ApiEndpoint(api.url, RELEASE_UID)), loaders=None, r_type="GET",
                 url=f"{api.url}/namespaces/")

    [headers] = api.received
    [(_, line)] = events.calls()
    assert sent_span(headers) == (line["trace_id"], line["span_id"])
    assert line["trace_id"] != CALLER_TRACE
    assert line["parent_span_id"] is None


def test_catalog_and_streamed_data_use_one_sdk_request_path(api, monkeypatch):
    from mainsequence.client import ResourceRelease

    from metatables.client import transfer
    from metatables.contracts.transfer import TransferLimitError

    calls = []
    sdk_request = ResourceRelease.request

    def capture(self, method, path, **kwargs):
        calls.append((self.uid, method, path, kwargs["stream"], kwargs["expected_rpc_url"]))
        return sdk_request(self, method, path, **kwargs)

    monkeypatch.setattr(ResourceRelease, "request", capture)
    session = release_session(ApiEndpoint(api.url, RELEASE_UID))
    assert session.get(api.url + "/namespaces/", params={"limit": 1}).json() == {"ok": True}
    monkeypatch.setattr(transfer, "DEFAULT_LIMITS", transfer.DEFAULT_LIMITS.model_copy(
        update={"max_response_bytes": 4}))
    with pytest.raises(TransferLimitError, match="transfer_response_too_large"):
        data_request(s=session, loaders=None, r_type="POST", url=api.url + "/read/",
                     payload={"json": {"limit": 1}}, retry_safe=True)
    assert calls == [
        (RELEASE_UID, "GET", "/namespaces/?limit=1", False, api.url),
        (RELEASE_UID, "POST", "/read/", True, api.url),
    ]
    assert len(api.received) == 2


@pytest.mark.parametrize("send", ["resource", "data"])
@pytest.mark.parametrize("target", ["local API", "outside the release address"])
def test_only_the_release_address_gets_the_trace_context(api, caller, events, send, target):
    if target == "local API":  # METATABLES_API_URL or the local launcher: no release
        session, url = release_session(ApiEndpoint(api.url)), f"{api.url}/namespaces/"
    else:
        session, url = release_session(ApiEndpoint(api.url, RELEASE_UID)), api.url.removesuffix("/api") + "/other/"
    if send == "data":
        data_request(s=session, loaders=None, r_type="GET", url=url, retry_safe=True)
    else:
        make_request(s=session, loaders=None, r_type="GET", url=url)

    [headers] = api.received
    assert "traceparent" not in headers and "baggage" not in headers
    assert events.calls() == []


def test_a_call_that_gets_no_answer_is_a_failed_span(caller, events, monkeypatch):
    with socket_bound_and_closed() as url:
        _grant(monkeypatch, url)
        with pytest.raises(requests.ConnectionError):
            release_session(ApiEndpoint(url, RELEASE_UID)).get(f"{url}/namespaces/", timeout=2)

    [(event, line)] = events.calls()
    assert event == "dependency.call.failed"
    assert (line["status_code"], line["outcome"], line["error_type"]) == (None, "failed", "ConnectionError")


class socket_bound_and_closed:
    """A loopback address nothing listens on."""

    def __enter__(self):
        import socket

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        return f"http://127.0.0.1:{port}/api"

    def __exit__(self, *exc):
        return False


def test_a_run_outside_any_trace_is_one_trace(api, events):
    """Without a caller's trace, a run's calls share the run's own trace (ADR 0034)."""
    from metatables.updaters.runner import run_trace

    endpoint = ApiEndpoint(api.url, RELEASE_UID)
    with run_trace():
        run = trace.get_current_span().get_span_context()
        for _ in range(2):
            make_request(s=release_session(endpoint), loaders=None, r_type="GET", url=f"{api.url}/namespaces/")

    lines = [line for _, line in events.calls()]
    assert len(lines) == 2
    assert {(line["trace_id"], line["parent_span_id"]) for line in lines} == {
        (format(run.trace_id, "032x"), format(run.span_id, "016x"))}
    assert not trace.get_current_span().get_span_context().is_valid


def test_a_run_inside_a_trace_keeps_it(caller):
    from metatables.updaters.runner import run_trace

    with run_trace():
        span = trace.get_current_span().get_span_context()
    assert (format(span.trace_id, "032x"), format(span.span_id, "016x")) == (CALLER_TRACE, CALLER_SPAN)


def test_an_update_runner_runs_in_its_trace(monkeypatch):
    from metatables.updaters import runner

    seen = []
    monkeypatch.setattr(runner.UpdateRunner, "_run",
                        lambda self: seen.append(trace.get_current_span().get_span_context()) or [])
    runner.UpdateRunner.run(object.__new__(runner.UpdateRunner))
    assert seen[0].is_valid
