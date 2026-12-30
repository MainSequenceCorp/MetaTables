"""Use SDK-issued release access without replacing the platform session."""

import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests
from urllib3.util import Timeout

from metatables.client.endpoint import (
    ApiReadinessTimeout,
    ApiResolutionError,
    _budget,
    _release_access,
    discovery_budget,
    resolve_api_endpoint,
)

_sessions = threading.local()


def _after_fork():
    global _sessions
    _sessions = threading.local()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class ApiLoaders:
    @property
    def auth_headers(self):
        return self.refresh_headers()

    def refresh_headers(self, force=False, session=None):
        from mainsequence.client import ResourceRelease, release_runtime_cache
        from mainsequence.client.utils import loaders

        endpoint = resolve_api_endpoint()
        target = urlsplit(endpoint.url)
        if os.environ.get("METATABLES_LOCAL_TOKEN") and target.scheme == "http" and target.hostname == "127.0.0.1":
            return {}
        if endpoint.release_uid is None:
            return loaders.refresh_headers(force=force, session=session)
        if force:
            release_runtime_cache.invalidate(endpoint.release_uid)
        if session is not None:
            # ReleaseCall authenticates each individual send. Never store a
            # hosted credential on a session that can outlive the replica.
            return {}
        release = ResourceRelease.by_uid(endpoint.release_uid)
        grant = _release_access(release, timeout=_budget(discovery_budget()), endpoint=endpoint)
        return {"Authorization": f"Bearer {grant.token}"}


api_loaders = ApiLoaders()


@contextmanager
def api_call(endpoint, method, url, seconds):
    """Prepare a single hosted send. Never replay a business operation here."""
    if (endpoint is None or endpoint.release_uid is None
            or not (url == endpoint.url or url.startswith(endpoint.url + "/"))):
        yield None
        return

    from mainsequence.client import ResourceRelease, release_runtime_cache, request_deadline

    release = ResourceRelease.by_uid(endpoint.release_uid)
    path = url[len(endpoint.url):] or "/"
    limit = _budget(seconds)
    deadline = time.monotonic() + limit
    with request_deadline(limit):
        _release_access(release, timeout=min(discovery_budget(), limit), endpoint=endpoint)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ApiReadinessTimeout("MetaTables admission deadline elapsed before dispatch.")
        with release.call(method, path, timeout=remaining, ready_timeout=remaining) as call:
            if call.url != endpoint.url + path:
                raise ApiResolutionError("The deployment endpoint changed before dispatch.")
            yield call
            if call.status_code in (401, 502, 503, 504):
                # Refresh evidence on the next attempt, even if the token
                # remains valid. The transfer policy alone decides on retries.
                release_runtime_cache.invalidate(endpoint.release_uid)


class _ReleaseSession(requests.Session):
    """SDK resource calls and ordinary catalog requests use the same release policy."""

    endpoint = None

    def send(self, request, **kwargs):
        timeout = kwargs.get("timeout")
        if isinstance(timeout, Timeout):
            seconds = timeout.total
        elif isinstance(timeout, tuple):
            seconds = sum(timeout)
        else:
            seconds = timeout
        with api_call(self.endpoint, request.method, request.url, seconds or discovery_budget()) as call:
            if call is not None:
                request.headers.update(call.headers)
                if isinstance(timeout, Timeout):
                    kwargs["timeout"] = Timeout(total=call.timeout, connect=timeout.connect_timeout,
                                                read=timeout.read_timeout)
                else:
                    kwargs["timeout"] = call.timeout
            response = super().send(request, **kwargs)
            if call is not None:
                call.record(response)
            return response


def release_session(endpoint):
    # Keep release Bearer headers out of the SDK's shared platform session and
    # keep concurrently executing client requests from changing each other's headers.
    if not hasattr(_sessions, "session"):
        session = _ReleaseSession()
        session.hooks["response"].append(lambda response, *args, **kwargs: note_runtime_signal(response))
        _sessions.session = session
    _sessions.session.endpoint = endpoint
    return _sessions.session


# Answers that can mean the API's runtime changed under a kept descriptor: a refused
# DataSource or runtime (409), dialect (422) or size (413), or an API that is
# unavailable or reconfiguring (503). Any of them drops it (MetaTables #106).
RUNTIME_SIGNALS = frozenset({409, 413, 422, 503})


def note_runtime_signal(response):
    if response.status_code in RUNTIME_SIGNALS:
        from metatables.client.runtime_context import forget_runtime_context
        forget_runtime_context()


def data_request(*, s, loaders, r_type, url, payload=None, time_out=None,
                 retry_safe=False, operation_id=None, chunk_key=None):
    """Isolate data calls from SDK and HTTP-adapter mutation retries.

    Authentication remains SDK-owned. Only operations explicitly declaring a
    retry-safe contract may repeat a request after an ambiguous failure.
    """
    from metatables.client.transfer import (
        DEFAULT_LIMITS,
        TransferDeadlineError,
        TransferLimitError,
        TransferOutcomeUnknown,
        TransferRetryExhausted,
        operation_deadline,
        operation_started,
        remaining_seconds,
    )

    limit = DEFAULT_LIMITS.deadline_seconds
    if time_out is not None:
        limit = min(limit, sum(time_out) if isinstance(time_out, tuple) else time_out)
    endpoint = getattr(s, "endpoint", None)
    started = time.monotonic()
    # Retry sleeps and streaming must also finish before the calling service
    # stops waiting, even if the API returns Retry-After on the first attempt.
    if endpoint is not None and endpoint.release_uid is not None:
        limit = _budget(limit)
    deadline = started + remaining_seconds(limit)
    # The deadline a failure reports: a paged read's whole collection when that is what bounds
    # this request (MetaTables #147), else the request's own.
    began = operation_started.get() if deadline < started + limit else None
    window = (started, deadline) if began is None else (began, operation_deadline.get())
    refreshed = False
    failure = None  # the last attempt's client-side error, chained into a deadline error
    session = _data_session(s)
    attempts = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if failure is not None:
                raise TransferDeadlineError(_client_failure_message(failure, url, payload, window)) from failure
            raise TransferDeadlineError("transfer_deadline_exceeded")
        if loaders is not None:
            session.headers.update(loaders.refresh_headers(session=session))
        attempts += 1
        request = dict(payload or {})
        # One attempt is one span, open until its body is read (ADR 0033).
        try:
            with api_call(endpoint, r_type, url, deadline - time.monotonic()) as call:
                if call is not None:
                    request["headers"] = {**(request.get("headers") or {}), **call.headers}
                    remaining = min(call.timeout, deadline - time.monotonic())
                    if remaining <= 0:
                        raise ApiReadinessTimeout("MetaTables transfer deadline elapsed before dispatch.")
                response = session.request(
                    r_type, url, **request, timeout=Timeout(connect=min(5, remaining), read=remaining, total=remaining),
                    stream=True, allow_redirects=False,
                )
                if call is not None:
                    call.record(response)
                # Bound bytes while receiving, including chunked responses.
                body = bytearray()
                with response:
                    for part in response.iter_content(chunk_size=64 * 1024):
                        if time.monotonic() >= deadline:
                            raise requests.Timeout("Data response deadline exceeded")
                        if len(body) + len(part) > DEFAULT_LIMITS.max_response_bytes:
                            if not retry_safe:
                                raise TransferOutcomeUnknown("Response exceeded the transfer budget; confirm the write outcome.",
                                    operation_id=operation_id, chunk_key=chunk_key)
                            raise TransferLimitError("transfer_response_too_large")
                        body.extend(part)
            response._content = bytes(body)
            response._content_consumed = True
        except requests.RequestException as exc:
            if not retry_safe:
                raise TransferOutcomeUnknown(
                    "Request outcome is unknown; inspect its receipt before resubmitting.",
                    operation_id=operation_id, chunk_key=chunk_key,
                ) from exc
            if attempts >= 3:
                raise TransferRetryExhausted("Read retry attempts exhausted.") from exc
            response, failure = None, exc
        if response is not None:
            failure = None
            note_runtime_signal(response)
            if response.status_code == 401 and not refreshed and loaders is not None:
                session.headers.update(loaders.refresh_headers(force=True, session=session))
                refreshed = True
                continue
            if response.status_code == 413 and chunk_key is None:
                raise TransferLimitError("Server transfer limit exceeded; narrow the selection or use batches.")
            if response.status_code == 408:
                raise TransferDeadlineError("Server transfer deadline exceeded.")
            if not retry_safe and response.status_code >= 500:
                raise TransferOutcomeUnknown(
                    f"Server returned HTTP {response.status_code}; confirm the outcome before resubmitting.",
                    operation_id=operation_id, chunk_key=chunk_key)
            if not retry_safe or response.status_code not in (429, 502, 503, 504):
                return response
            if attempts >= 3:
                raise TransferRetryExhausted(f"Read retry attempts exhausted (HTTP {response.status_code}).")
        delay = 0.25 * 2 ** (attempts - 1)
        retry_after = response.headers.get("Retry-After") if response is not None else None
        if retry_after:
            try:
                delay = max(delay, float(retry_after))
            except ValueError:
                try:
                    delay = max(delay, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    pass
        if delay >= deadline - time.monotonic():
            if failure is not None:
                raise TransferDeadlineError(_client_failure_message(failure, url, payload, window)) from failure
            if retry_after:
                raise TransferDeadlineError(
                    f"HTTP {response.status_code} from {_request_label(url, payload)} asked to retry after "
                    f"{retry_after}, which exceeds the remaining transfer deadline.")
            raise TransferDeadlineError(
                f"HTTP {response.status_code} from {_request_label(url, payload)}; no time left to retry "
                f"within the {round(window[1] - window[0], 1):g} s transfer deadline.")
        time.sleep(delay)


def _data_session(s):
    """This thread's session for data requests, carrying only the caller session's state.

    It is kept so its connections are reused between requests (MetaTables #149). It is a
    plain session: do not copy SDK adapters, they may retry POST, PUT and DELETE internally.
    Each call replaces its headers, cookies and TLS settings with the caller session's, so
    no request carries another caller's credentials.
    """
    session = getattr(_sessions, "data", None)
    if session is None:
        session = _sessions.data = requests.Session()
    session.headers = requests.utils.default_headers()
    session.headers.update(s.headers)
    session.cookies = requests.cookies.cookiejar_from_dict({})
    session.cookies.update(s.cookies)
    session.verify, session.cert = s.verify, s.cert
    session.proxies = dict(s.proxies)
    session.trust_env = s.trust_env
    return session


def _request_label(url, payload):
    """The route and, for a paged read, the page's offset."""
    label = urlsplit(url).path or url
    body = (payload or {}).get("json")
    if isinstance(body, dict) and body.get("offset") is not None:
        label += f" at offset {body['offset']}"
    return label


def _client_failure_message(failure, url, payload, window):
    """What ran out when a request failed on the client and its deadline left no time to retry."""
    what = "timed out" if isinstance(failure, requests.Timeout) else "failed"
    began, deadline = window
    return (f"Request to {_request_label(url, payload)} {what} on the client "
            f"({type(failure).__name__}); {time.monotonic() - began:.1f} s of the "
            f"{round(deadline - began, 1):g} s transfer deadline used.")


def effective_transfer_limits(resource=None):
    """The API's transfer limits from its runtime descriptor; old APIs use safe defaults.

    A hosted API's descriptor is kept per endpoint, so a transfer sends no request
    of its own; a 413 drops it and the next transfer asks again (MetaTables #106).
    """
    from metatables.client.runtime_context import get_runtime_context
    from metatables.client.transfer import DEFAULT_LIMITS

    advertised = get_runtime_context().transfer_limits
    if advertised is None:
        return DEFAULT_LIMITS.model_copy(update={"chunk_receipts": False})
    if advertised.version != 1:
        raise ValueError(f"Unsupported transfer contract version: {advertised.version}")
    return advertised
