"""Focused transfer boundaries and failure recovery; no external database."""

import asyncio
import base64
import gzip
import itertools
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pandas as pd
import pytest
import requests
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from metatables.api.backend.backends.pages import collect_page
from metatables.api.backend.persistence.models import Base, UploadReceipt
from metatables.api.backend.persistence.upload_receipts import ReceiptError, claim, finish
from metatables.client.transfer import (
    DEFAULT_LIMITS,
    CollectionBudget,
    PageBudget,
    TransferDeadlineError,
    TransferLimitError,
    TransferOutcomeUnknown,
    TransferRetryExhausted,
)


def cursor(rows, sizes=None):
    """A DB-API ``fetchmany`` over ``rows`` that records each requested size."""
    source = iter(rows)

    def fetchmany(size):
        if sizes is not None:
            sizes.append(size)
        return list(itertools.islice(source, size))
    return fetchmany


def test_byte_short_page_keeps_continuation_and_rejects_zero_progress(monkeypatch):
    from metatables.api.backend.backends import pages
    small = DEFAULT_LIMITS.model_copy(update={"max_response_bytes": 100, "envelope_reserve_bytes": 20,
                                             "max_row_bytes": 80})
    monkeypatch.setattr(pages, "PageBudget", lambda: PageBudget(small))
    rows = [{"value": "a" * 30, "id": n} for n in range(5)]
    result = []
    offset = 0
    while True:
        batch, more = collect_page(cursor(rows[offset:]), 5)
        result.extend(batch)
        offset += len(batch)
        if not more:
            break
    assert result == rows
    with pytest.raises(TransferLimitError):
        collect_page(cursor([{"value": "a" * 100}]), 5)
    with pytest.raises(TransferLimitError):
        collect_page(cursor(rows), 5, latest=True)


def test_a_page_costs_the_same_fetches_however_many_rows_it_holds():
    # Each fetch is a database round trip; one per row made a 198-row page take
    # 28 s through a 140 ms link (MetaTables #74).
    def fetches(count, limit, *, width=20):
        rows, sizes = [{"id": n, "value": "x" * width} for n in range(count)], []
        page, more = collect_page(cursor(rows, sizes), limit)
        assert page == rows[:len(page)] and more is (len(page) < count)
        return len(page), sizes

    for count in (10, 198, 2000, 5000):
        assert fetches(count, 5000) == (count, [7, 4994])
    assert fetches(10_000, 500) == (500, [7, 494])
    # Large rows end the page at the byte budget: a batch asks for no more rows
    # than the response still holds, and the last one checks that none fits.
    width = 100_000
    rows, sizes = fetches(200, 500, width=width)
    room = DEFAULT_LIMITS.max_response_bytes - DEFAULT_LIMITS.envelope_reserve_bytes
    assert (rows, sizes) == (83, [7, 76, 1]) and rows * width <= room


def test_collection_limits_do_not_return_partial_success():
    budget = CollectionBudget(max_rows=2, max_bytes=1000)
    budget.add([{"x": 1}, {"x": 2}])
    with pytest.raises(TransferLimitError):
        budget.add([{"x": 3}])
    budget.deadline = 0
    with pytest.raises(TransferDeadlineError):
        budget.check()


def test_body_limit_counts_chunked_input_before_application():
    from metatables.api.app.transfer import TransferMiddleware
    invoked = []
    async def app(scope, receive, send):
        invoked.append(True)
    middleware = TransferMiddleware(app, DEFAULT_LIMITS.model_copy(update={"max_request_bytes": 10}))
    messages = iter([{"type": "http.request", "body": b"123456", "more_body": True},
                     {"type": "http.request", "body": b"123456", "more_body": False}])
    sent = []
    async def receive():
        return next(messages)
    async def send(value):
        sent.append(value)
    asyncio.run(middleware({"type": "http", "path": "/meta-tables/run-query/"}, receive, send))
    assert not invoked
    assert sent[0]["status"] == 413


def test_disconnect_reaches_active_database_cancellation():
    from threading import Event

    from metatables.api.app.transfer import TransferMiddleware
    from metatables.contracts.transfer import on_disconnect

    cancelled = Event()
    async def exercise():
        ready = asyncio.Event()
        reads = 0
        async def receive():
            nonlocal reads
            reads += 1
            if reads == 1:
                return {"type": "http.request", "body": b"{}"}
            await ready.wait()
            return {"type": "http.disconnect"}
        async def send(message):
            pass
        async def app(scope, receive, send):
            await receive()
            unregister = on_disconnect(cancelled.set)
            ready.set()
            assert await asyncio.to_thread(cancelled.wait, 1)
            unregister()
        await TransferMiddleware(app)({"type": "http", "path": "/meta-tables/run-query/"}, receive, send)
    asyncio.run(exercise())
    assert cancelled.is_set()


def test_transport_disables_nested_write_retries_and_preserves_local_headers(monkeypatch):
    from metatables.client.transport import data_request
    attempts = []
    def request(self, *args, **kwargs):
        attempts.append(dict(self.headers))
        assert all(adapter.max_retries.total == 0 for adapter in self.adapters.values())
        raise requests.ConnectionError("lost acknowledgement")
    monkeypatch.setattr(requests.Session, "request", request)
    session = requests.Session()
    session.headers["X-MetaTables-Local-Token"] = "private-test-token"
    with pytest.raises(TransferOutcomeUnknown):
        data_request(s=session, loaders=None, r_type="GET", url="http://127.0.0.1:18500/set-last-update-index-time/")
    assert len(attempts) == 1
    assert attempts[0]["X-MetaTables-Local-Token"] == "private-test-token"
    monkeypatch.setattr("metatables.client.transport.time.sleep", lambda _: None)
    with pytest.raises(TransferRetryExhausted):
        data_request(s=session, loaders=None, r_type="POST", url="http://127.0.0.1:18500/read/", retry_safe=True)
    assert len(attempts) == 4


def test_data_requests_reuse_one_connection_and_carry_only_their_callers_state():
    # Each data request once opened a new session and connection (MetaTables #149).
    import http.server
    import threading

    from metatables.client.transport import data_request

    seen = []

    class Server(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep the connection open between requests

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.client_address, self.headers.get("X-Caller"), self.headers.get("Cookie")))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.send_header("Set-Cookie", "server=state")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/read/"
    first, second = requests.Session(), requests.Session()
    first.headers["X-Caller"] = "first"
    first.cookies.set("caller", "first")
    try:
        for caller in (first, second, first):
            response = data_request(s=caller, loaders=None, r_type="POST", url=url,
                                    payload={"json": {}}, retry_safe=True)
            assert response.status_code == 200
    finally:
        server.shutdown()
        server.server_close()
    assert len({address for address, _, _ in seen}) == 1
    assert [(caller, cookie) for _, caller, cookie in seen] == [
        ("first", "caller=first"), (None, None), ("first", "caller=first")]


def test_a_client_timeout_is_reported_as_one_and_chained(monkeypatch):
    # A read that runs out of its budget waiting for the server once said
    # "Retry-After exceeds the remaining transfer deadline" with no cause (MetaTables #147).
    import time

    from metatables.client.transport import data_request
    from metatables.contracts.transfer import operation_deadline

    def timeout(self, *args, **kwargs):
        raise requests.ReadTimeout("read timed out")
    monkeypatch.setattr(requests.Session, "request", timeout)
    token = operation_deadline.set(time.monotonic() + 0.2)
    try:
        with pytest.raises(TransferDeadlineError) as raised:
            data_request(s=requests.Session(), loaders=None, r_type="POST",
                         url="http://127.0.0.1:18500/time-index-meta-tables/x/get-data-between-dates-from-remote/",
                         payload={"json": {"limit": 500, "offset": 6000}}, retry_safe=True)
    finally:
        operation_deadline.reset(token)
    message = str(raised.value)
    assert "Retry-After" not in message
    assert "get-data-between-dates-from-remote/ at offset 6000 timed out on the client" in message
    assert "transfer deadline used" in message
    assert isinstance(raised.value.__cause__, requests.ReadTimeout)


def test_a_late_page_reports_its_whole_reads_deadline(monkeypatch):
    # A late page's own share of the read's budget is a few seconds and says nothing
    # about how long the read ran; the message reports the read's (MetaTables #147).
    import re
    import time

    from metatables.client.transport import data_request

    def timeout(self, *args, **kwargs):
        raise requests.ReadTimeout("read timed out")
    monkeypatch.setattr(requests.Session, "request", timeout)
    budget = CollectionBudget(deadline_seconds=30)
    budget.started, budget.deadline = time.monotonic() - 29.8, time.monotonic() + 0.2
    with budget.window(), pytest.raises(TransferDeadlineError) as raised:
        data_request(s=requests.Session(), loaders=None, r_type="POST",
                     url="http://127.0.0.1:18500/time-index-meta-tables/x/get-data-between-dates-from-remote/",
                     payload={"json": {"limit": 500, "offset": 6000}}, retry_safe=True)
    assert re.search(r"at offset 6000 timed out on the client \(ReadTimeout\); (29|30)\.\d s of the 30 s "
                     r"transfer deadline used\.$", str(raised.value)), str(raised.value)


def test_a_request_bounded_by_its_own_limit_reports_that_limit(monkeypatch):
    # A collection longer than one request's limit is not what ran out.
    from metatables.client.transport import data_request

    def timeout(self, *args, **kwargs):
        raise requests.ReadTimeout("read timed out")
    monkeypatch.setattr(requests.Session, "request", timeout)
    with CollectionBudget(deadline_seconds=600).window(), pytest.raises(TransferDeadlineError) as raised:
        data_request(s=requests.Session(), loaders=None, r_type="POST", url="http://127.0.0.1:18500/read/",
                     time_out=0.2, retry_safe=True)
    assert "of the 0.2 s transfer deadline used" in str(raised.value)


def test_a_retry_after_beyond_the_deadline_names_the_response(monkeypatch):
    from metatables.client.transport import data_request

    def busy(self, *args, **kwargs):
        response = requests.Response()
        response.status_code, response.raw = 503, None
        response.headers["Retry-After"] = "3600"
        response._content, response._content_consumed = b"", True
        response.iter_content = lambda chunk_size: iter(())
        return response
    monkeypatch.setattr(requests.Session, "request", busy)
    with pytest.raises(TransferDeadlineError, match=r"HTTP 503 from /read/ asked to retry after 3600") as raised:
        data_request(s=requests.Session(), loaders=None, r_type="POST", url="http://127.0.0.1:18500/read/",
                     retry_safe=True)
    assert raised.value.__cause__ is None


def test_upload_sizing_stable_keys_and_partial_outcome(monkeypatch):
    from metatables.client import upload
    limits = DEFAULT_LIMITS.model_copy(update={"max_chunk_rows": 2, "max_row_bytes": 100,
                                             "max_decoded_bytes": 60})
    monkeypatch.setattr(upload, "effective_transfer_limits", lambda _: limits)
    calls = []
    def request(**kwargs):
        body = kwargs["payload"]["json"]
        decoded = gzip.decompress(base64.b64decode(body["data"]))
        assert len(decoded) <= limits.max_decoded_bytes
        assert "chunk_stats" not in body
        calls.append(body)
        return SimpleNamespace(status_code=204)
    monkeypatch.setattr(upload, "data_request", request)
    resource = SimpleNamespace(build_session=lambda: None, LOADERS=None, get_object_url=lambda: "http://127.0.0.1:18500")
    frame = pd.DataFrame([{"x": "a" * 20}] * 5)
    op = str(uuid4())
    upload.upload_frame(resource, frame, update_uid=uuid4(), chunk_size=50_000,
                        overwrite=False, operation_id=op)
    original = list(calls)
    calls.clear()
    upload.upload_frame(resource, frame, update_uid=uuid4(), chunk_size=50_000,
                        overwrite=False, operation_id=op)
    assert calls == original
    def fail(**kwargs):
        raise requests.ConnectionError("failure after prior chunks")
    monkeypatch.setattr(upload, "data_request", fail)
    with pytest.raises(requests.ConnectionError) as error:
        upload.upload_frame(resource, frame, update_uid=uuid4(), chunk_size=2,
                            overwrite=False, operation_id=op)
    assert error.value.operation_id == op
    assert error.value.completed_chunks == 0


def test_a_failed_write_says_where_and_why_and_an_older_api_still_conflicts(monkeypatch):
    from metatables.client import upload
    from metatables.contracts.transfer import TransferConflictError, TransferWriteError

    monkeypatch.setattr(upload, "effective_transfer_limits", lambda _: DEFAULT_LIMITS)
    resource = SimpleNamespace(build_session=lambda: None, LOADERS=None, get_object_url=lambda: "http://127.0.0.1:18500")

    def refused(detail):
        monkeypatch.setattr(upload, "data_request", lambda **kwargs: SimpleNamespace(
            status_code=409, text=json.dumps({"detail": detail}), json=lambda: {"detail": detail}))
        with pytest.raises(TransferConflictError) as error:
            upload.upload_frame(resource, pd.DataFrame([{"x": 1}]), update_uid=uuid4(), chunk_size=1, overwrite=False)
        assert error.value.chunk_key and error.value.completed_chunks == 0
        return error.value

    older = refused("physical_time_index_write_failed")
    assert type(older) is TransferConflictError and "physical_time_index_write_failed" in str(older)
    error = refused({
        "code": "physical_time_index_write_failed", "step": "lock", "cause": "lock_timeout",
        "transient": True, "database_code": "55P03", "message": "The write failed.", "trace_id": "a" * 32})
    assert type(error) is TransferWriteError
    assert (error.step, error.cause, error.transient, error.database_code, error.trace_id) == (
        "lock", "lock_timeout", True, "55P03", "a" * 32)
    assert str(error).endswith(
        "The write failed. Nothing of the chunk was written. The cause may pass on its own. API trace " + "a" * 32 + ".")


def test_receipt_claim_race_restart_conflict_and_controlled_retry(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'receipts.sqlite'}")
    Base.metadata.create_all(engine)
    payload = SimpleNamespace(chunk_key=uuid4(), operation_id=uuid4(), overwrite=False, retry_failed=False)
    actor = SimpleNamespace(user_uid=uuid4())
    table = SimpleNamespace(uid=uuid4(), data_source_uid=uuid4())
    update = uuid4()
    def attempt():
        with Session(engine) as session:
            try:
                return claim(session, payload=payload, actor=actor, table=table,
                             update_uid=update, records=[{"x": 1}])
            except ReceiptError as exc:
                return exc.status_code
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: attempt(), range(2)))
    assert sorted(results, key=str) == [409, "claimed"]
    with Session(engine) as session:
        finish(session, payload.chunk_key, "applied")
        session.commit()
    engine.dispose()  # New process/connection still sees the acknowledgement.
    assert attempt() == "applied"
    with Session(engine) as session:
        with pytest.raises(ReceiptError) as error:
            claim(session, payload=payload, actor=actor, table=table,
                  update_uid=update, records=[{"x": 2}])
        assert error.value.status_code == 409
        finish(session, payload.chunk_key, "reconciliation_required")
        session.commit()
    payload.retry_failed = True
    assert attempt() == 409
    with Session(engine) as session:
        finish(session, payload.chunk_key, "failed")
        session.commit()
    assert attempt() == "claimed"
    with Session(engine) as session:
        assert session.get(UploadReceipt, payload.chunk_key).status == "running"
        old_attempt = session.get(UploadReceipt, payload.chunk_key).attempt_uid
    with Session(engine) as session:
        receipt = session.get(UploadReceipt, payload.chunk_key)
        receipt.attempt_uid = uuid4()
        receipt.status = "failed"
        session.commit()
    with Session(engine) as session:
        session.info["upload_claim_attempt"] = old_attempt
        finish(session, payload.chunk_key, "applied")
        session.commit()
        assert session.get(UploadReceipt, payload.chunk_key).status == "failed"
    engine.dispose()


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("finished", [False, True])
def test_sql_early_read_stops_but_write_finishes_all_results(write, finished):
    from contextlib import contextmanager

    from metatables.api.backend.backends.restricted_sql import RestrictedSQL

    class Cursor:
        description = [("x",)]
        rowcount = 25
        def __init__(self):
            self.fetched = 0
        def fetchone(self):
            self.fetched += 1
            return (self.fetched,) if self.fetched <= 25 else None
    cursor = Cursor()
    completed, closed = [], []
    @contextmanager
    def connection(*args, **kwargs):
        yield object()
    access = SimpleNamespace(connection=connection, result_cursor=lambda _: cursor,
        submit=lambda *args: None, cancel=lambda *args: None,
        complete=lambda _: completed.append(True),
        close_result=lambda conn, cur, incomplete: closed.append(incomplete),
        finished=lambda _: finished,
        written_relations=lambda conn: frozenset({("main", "t")}))
    backend = SimpleNamespace(access=access,
        source=SimpleNamespace(storage_access_mode="read_write", status="AVAILABLE"),
        descriptor=SimpleNamespace(dialect="sqlite"))
    result = RestrictedSQL(backend).execute(identity=None, sql_text="caller SQL unchanged",
                                           operation="insert" if write else "select", max_rows=2)
    assert result["pagination"]["next_offset"] == 2
    # A page that ended with the result keeps its connection and still reports more (#123).
    assert cursor.fetched == (26 if write else 2)
    assert completed == ([True] if write or finished else [])
    assert closed == [not write and not finished]
    # Only a write asks what it changed, for the route's statistics rebuild (MetaTables #117).
    assert result.get("written_relations") == ({("main", "t")} if write else None)


@pytest.mark.parametrize("ready, expected", [
    # Nothing buffered: fetch would wait on the server.
    ([], False),
    # An unread row: the page really truncated the result.
    (["row"], False),
    # The terminal result arrived but protocol completion is still on its way.
    (["end"], False),
    # Both arrived: the result is complete and the connection reusable.
    (["end", None], True),
])
def test_postgresql_stream_finished_never_waits(monkeypatch, ready, expected):
    from psycopg.pq import ExecStatus

    from metatables.api.backend.backends import streaming
    results = {"row": SimpleNamespace(status=ExecStatus.SINGLE_TUPLE, ntuples=1),
               "end": SimpleNamespace(status=ExecStatus.TUPLES_OK, command_tuples=1)}
    buffered = iter(ready)
    def fetch(_):
        item = next(buffered, "wait")
        if item == "wait":
            yield "WAIT_R"
            raise AssertionError("finished() waited on the server")
        return results.get(item)
    monkeypatch.setattr(streaming, "fetch", fetch)
    consumed = []
    pgconn = SimpleNamespace(consume_input=lambda: consumed.append(True))
    inner = SimpleNamespace(_pgconn=pgconn, _tx=SimpleNamespace(set_pgresult=lambda *a, **k: None))
    inner._stream_fetchone_gen = lambda first: streaming.CommandStreamCursor._stream_fetchone_gen(
        inner, first)
    cursor = object.__new__(streaming.StreamingCursor)
    cursor.cursor, cursor.first = inner, None
    assert cursor.finished() is expected
    assert consumed == [True]


def test_postgresql_stream_finished_keeps_an_unreturned_first_row():
    from metatables.api.backend.backends import streaming
    cursor = object.__new__(streaming.StreamingCursor)
    cursor.cursor, cursor.first = None, ("row",)
    assert cursor.finished() is False


def test_postgresql_stream_command_completion_preserves_affected_count(monkeypatch):
    from psycopg.pq import ExecStatus

    from metatables.api.backend.backends import streaming
    result = SimpleNamespace(status=ExecStatus.COMMAND_OK, command_tuples=7)
    results = iter([result, None])
    def fetch(_):
        if False:
            yield
        return next(results)
    monkeypatch.setattr(streaming, "fetch", fetch)
    cursor = SimpleNamespace(_pgconn=None)
    iterator = streaming.CommandStreamCursor._stream_fetchone_gen(cursor, True)
    with pytest.raises(StopIteration):
        next(iterator)
    assert cursor._rowcount == 7


def test_time_reader_yields_typed_pages_and_stops_without_prefetch(monkeypatch):
    from uuid import uuid4

    from metatables import TimeIndexMetaTable
    from metatables.models import base
    table = TimeIndexMetaTable.model_construct(uid=uuid4())
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setattr(TimeIndexMetaTable, "build_session", classmethod(lambda cls: None))
    monkeypatch.setattr(TimeIndexMetaTable, "_require_time_indexed_table_contract",
        lambda _: ("time", ["time", "id"], {"time": "timestamptz", "id": "text", "x": "int64"}))
    calls = []
    def request(**kwargs):
        calls.append(kwargs["payload"]["json"])
        return SimpleNamespace(status_code=200, json=lambda: {
            "results": [{"time": "2026-09-30T10:00:00Z", "id": "a", "x": 1}], "next_offset": 1})
    monkeypatch.setattr(base, "data_request", request)
    iterator = table.iter_batches(page_size=1)
    page = next(iterator)
    iterator.close()
    assert len(calls) == 1
    assert page.index.names == ["time", "id"]
    assert str(page.index.get_level_values("time").dtype) == "datetime64[ns, UTC]"
    assert page.iloc[0]["x"] == 1
    with pytest.raises(TransferLimitError):
        table.get_data_between_dates_from_api(max_rows=1)
