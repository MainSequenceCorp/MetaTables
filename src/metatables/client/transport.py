"""Use SDK-issued release access without replacing the platform session."""

import os
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import requests
from urllib3.util import Timeout

from metatables.client.endpoint import (
    ApiResolutionError,
    _release_access,
    _validate_url,
    resolve_api_endpoint,
)

_lock = threading.RLock()
_credentials = WeakKeyDictionary()
_sessions = threading.local()


def _after_fork():
    global _lock, _credentials, _sessions
    _lock = threading.RLock()
    _credentials = WeakKeyDictionary()
    _sessions = threading.local()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def remember_release_access(endpoint, access):
    from mainsequence.client.utils import SessionJWTAuthProvider

    if (access.get("mode") != "token" or not isinstance(access.get("token"), str)
            or not access["token"].strip()):
        raise ApiResolutionError("The SDK returned no usable access credential for the MetaTables release.")
    if _validate_url(access["rpc_url"]) != endpoint.url:
        raise ApiResolutionError("The deployment endpoint changed; reset API discovery before starting a new operation.")
    with _lock:
        # The SDK owns Bearer formatting. Empty refresh_token deliberately keeps
        # this release credential independent of the platform refresh credential.
        _credentials[endpoint] = SessionJWTAuthProvider(access_token=access["token"], refresh_token="")


class ApiLoaders:
    @property
    def auth_headers(self):
        return self.refresh_headers()

    def refresh_headers(self, force=False, session=None):
        from mainsequence.client import ResourceRelease
        from mainsequence.client.utils import AuthError, loaders

        endpoint = resolve_api_endpoint()
        target = urlsplit(endpoint.url)
        if os.environ.get("METATABLES_LOCAL_TOKEN") and target.scheme == "http" and target.hostname == "127.0.0.1":
            # Local admission is owned by the launcher's private token. The API
            # already resolved the developer's SDK identity during startup.
            return {}
        if endpoint.release_uid is None:
            return loaders.refresh_headers(force=force, session=session)
        with _lock:
            if force or endpoint not in _credentials:
                release = ResourceRelease(uid=endpoint.release_uid, release_kind="fastapi")
                try:
                    remember_release_access(endpoint, _release_access(release))
                except ApiResolutionError as exc:
                    # Let the SDK stop its single credential-refresh attempt;
                    # this is not a transport failure to retry repeatedly.
                    raise AuthError(str(exc)) from exc
            return _credentials[endpoint].get_headers()


api_loaders = ApiLoaders()


def api_call(endpoint, method, url):
    """The span of one send to the hosted API (ADR 0033), or ``None``.

    Only a send to the address the platform gave for the API's release is a span and
    carries the caller's trace context; a local development API gets neither
    (SDK ADR 0042). ``route`` is the path after that address.
    """
    if endpoint is None or endpoint.release_uid is None:
        return None
    if url != endpoint.url and not url.startswith(endpoint.url + "/"):
        return None
    from mainsequence.instrumentation import dependency_call

    return dependency_call("release", method, url[len(endpoint.url):] or "/", name=endpoint.release_uid)


class _ReleaseSession(requests.Session):
    """The session of the hosted API's release: each send is one span (ADR 0033)."""

    endpoint = None

    def send(self, request, **kwargs):
        call = api_call(self.endpoint, request.method, request.url)
        with call or nullcontext():
            if call is not None:
                # A header the caller set wins.
                for name, value in call.headers().items():
                    request.headers.setdefault(name, value)
            response = super().send(request, **kwargs)
            if call is not None:
                call.status_code = response.status_code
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
    started = time.monotonic()
    deadline = started + remaining_seconds(limit)
    # The deadline a failure reports: a paged read's whole collection when that is what bounds
    # this request (MetaTables #147), else the request's own.
    began = operation_started.get() if deadline < started + limit else None
    window = (started, deadline) if began is None else (began, operation_deadline.get())
    refreshed = False
    failure = None  # the last attempt's client-side error, chained into a deadline error
    session = _data_session(s)
    endpoint = getattr(s, "endpoint", None)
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
        call = api_call(endpoint, r_type, url)
        if call is not None:
            request["headers"] = {**call.headers(), **(request.get("headers") or {})}
        try:
            with call or nullcontext():
                response = session.request(
                    r_type, url, **request, timeout=Timeout(connect=min(5, remaining), read=remaining, total=remaining),
                    stream=True, allow_redirects=False,
                )
                if call is not None:
                    call.status_code = response.status_code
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
