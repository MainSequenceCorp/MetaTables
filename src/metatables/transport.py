"""Use SDK-issued release access without replacing the platform session."""

import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlsplit
from weakref import WeakKeyDictionary

import requests
from urllib3.util import Timeout

from .endpoint import (
    ApiEndpoint,
    ApiResolutionError,
    _release_access,
    _validate_url,
    api_endpoint_scope,
    deployment_name,
    resolve_api_endpoint,
)

_lock = threading.RLock()
_credentials = WeakKeyDictionary()
_sessions = threading.local()
# A delegated operation's calls leave only through its sender (ADR 0020). This
# host never resolves, so a request that skipped the sender would fail closed.
DELEGATED_API_URL = "https://delegated.metatables.invalid"
_delegated_send = ContextVar("metatables_delegated_send", default=None)


class DelegatedSession(requests.Session):
    """Send each request as a path on the API release, through the operation's sender."""

    def __init__(self, send):
        super().__init__()
        self._send = send

    def request(self, method, url, params=None, data=None, json=None, files=None, timeout=None, **_):
        if files:
            raise ValueError("A delegated MetaTables call sends no files.")
        target = urlsplit(url)
        # Pagination links name the API's own host; only their path and query are reused.
        query = parse_qsl(target.query, keep_blank_values=True)
        for key, value in (params or {}).items():
            query += [(key, item) for item in value] if isinstance(value, (list, tuple)) else [(key, value)]
        if isinstance(timeout, tuple):  # requests' (connect, read) pair
            timeout = sum(part for part in timeout if part is not None)
        return self._send(method.upper(), target.path or "/", params=query or None, json=json,
                          content=data, timeout=timeout if isinstance(timeout, (int, float)) else None)


@contextmanager
def delegated_api(send, release_uid: str):
    """Send this operation's MetaTables calls through ``send`` to API release ``release_uid``.

    ``send(method, path, *, params, json, content, timeout)`` returns a ``requests.Response``.
    No platform or release credential is read: the sender's owner attaches its own.
    """
    token = _delegated_send.set(send)
    try:
        with api_endpoint_scope(ApiEndpoint(DELEGATED_API_URL, release_uid, deployment_name())):
            yield
    finally:
        _delegated_send.reset(token)


def delegated_session():
    send = _delegated_send.get()
    return None if send is None else DelegatedSession(send)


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

        if _delegated_send.get() is not None:
            return {}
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


def release_session():
    # Keep release Bearer headers out of the SDK's shared platform session and
    # keep concurrently executing client requests from changing each other's headers.
    if not hasattr(_sessions, "session"):
        _sessions.session = requests.Session()
    return _sessions.session


def data_request(*, s, loaders, r_type, url, payload=None, time_out=None,
                 retry_safe=False, operation_id=None, chunk_key=None):
    """Isolate data calls from SDK and HTTP-adapter mutation retries.

    Authentication remains SDK-owned. Only operations explicitly declaring a
    retry-safe contract may repeat a request after an ambiguous failure.
    """
    from .transfer import (
        DEFAULT_LIMITS,
        TransferDeadlineError,
        TransferLimitError,
        TransferOutcomeUnknown,
        TransferRetryExhausted,
        remaining_seconds,
    )

    limit = DEFAULT_LIMITS.deadline_seconds
    if time_out is not None:
        limit = min(limit, sum(time_out) if isinstance(time_out, tuple) else time_out)
    if isinstance(s, DelegatedSession):
        response = s.request(r_type, url, **(payload or {}), timeout=remaining_seconds(limit))
        if len(response.content) > DEFAULT_LIMITS.max_response_bytes:
            raise TransferLimitError("transfer_response_too_large")
        return response
    deadline = time.monotonic() + remaining_seconds(limit)
    refreshed = False
    # Do not copy SDK adapters: they may retry POST, PUT and DELETE internally.
    with requests.Session() as session:
        session.headers.update(s.headers)
        session.cookies.update(s.cookies)
        session.verify, session.cert = s.verify, s.cert
        session.proxies.update(s.proxies)
        session.trust_env = s.trust_env
        attempts = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransferDeadlineError("transfer_deadline_exceeded")
            if loaders is not None:
                session.headers.update(loaders.refresh_headers(session=session))
            attempts += 1
            try:
                response = session.request(
                    r_type, url, **(payload or {}), timeout=Timeout(connect=min(5, remaining), read=remaining, total=remaining),
                    stream=True, allow_redirects=False,
                )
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
                response = None
            if response is not None:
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
            if response is not None and response.headers.get("Retry-After"):
                value = response.headers["Retry-After"]
                try:
                    delay = max(delay, float(value))
                except ValueError:
                    try:
                        delay = max(delay, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
                    except (TypeError, ValueError, OverflowError):
                        pass
            if delay >= deadline - time.monotonic():
                raise TransferDeadlineError("Retry-After exceeds the remaining transfer deadline.")
            time.sleep(delay)


def effective_transfer_limits(resource):
    """Refresh capabilities once per logical transfer; old APIs use safe defaults."""
    from .transfer import DEFAULT_LIMITS, TransferLimits

    response = data_request(s=resource.build_session(), loaders=resource.LOADERS,
                            r_type="GET", url=resolve_api_endpoint().url.rstrip("/") + "/runtime-context/",
                            retry_safe=True, payload={"params": {"transfer_contract": 1}})
    if response.status_code in (404, 405):
        return DEFAULT_LIMITS.model_copy(update={"chunk_receipts": False})
    from mainsequence.client.exceptions import raise_for_response
    if response.status_code != 200:
        raise_for_response(response)
    advertised = response.json().get("transfer_limits")
    if not advertised:
        return DEFAULT_LIMITS.model_copy(update={"chunk_receipts": False})
    result = TransferLimits.model_validate(advertised)
    if result.version != 1:
        raise ValueError(f"Unsupported transfer contract version: {result.version}")
    return result
