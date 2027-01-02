"""Use SDK-issued release access without replacing the platform session."""

import logging
import os
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests
from mainsequence.client import (
    ReleaseColdStartTimeoutError,
    ReleaseRequestTimeoutError,
    request_deadline,
)
from mainsequence.client.exceptions import ServerError
from mainsequence.client.utils import DEFAULT_TIMEOUT
from urllib3.util import Timeout

from metatables.client.endpoint import (
    ApiRelease,
    _budget,
    discovery_budget,
    release_errors,
    selected_local_url,
)

logger = logging.getLogger(__name__)
_sessions = threading.local()


def _after_fork():
    global _sessions
    _sessions = threading.local()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class ApiLoaders:
    """Only explicit local sessions can use the SDK platform credential loader."""

    def __get__(self, instance, owner):
        from mainsequence.client.utils import loaders

        local = selected_local_url()
        if local is None:
            # ResourceRelease.request authenticates and handles a stale credential once.
            # Returning None also disables make_request's separate 401 retry.
            return None
        target = urlsplit(local)
        if os.environ.get("METATABLES_LOCAL_TOKEN") and target.scheme == "http" and target.hostname == "127.0.0.1":
            return None
        return loaders


api_loaders = ApiLoaders()


def _is_hosted(endpoint, url):
    return (endpoint is not None and endpoint.release_uid is not None
            and (url == endpoint.url or url.startswith(endpoint.url + "/")))


def _hosted_request(endpoint, method, url, seconds, **kwargs):
    """Send every hosted catalog and data request through the SDK."""
    path = url[len(endpoint.url):] or "/"
    release = ApiRelease.by_uid(endpoint.release_uid)
    ready = min(discovery_budget(), seconds)
    with release_errors(ready), request_deadline(seconds):
        return release.request(
            method, path, timeout=seconds, ready_timeout=ready,
            expected_rpc_url=endpoint.url, **kwargs,
        )


class _ReleaseSession(requests.Session):
    """Bridge the SDK ORM's prepared catalog requests to the release transport."""

    endpoint = None

    def send(self, request, **kwargs):
        if not _is_hosted(self.endpoint, request.url):
            return super().send(request, **kwargs)
        timeout = kwargs.get("timeout")
        if isinstance(timeout, Timeout):
            timeout = timeout.total
        elif isinstance(timeout, tuple):
            timeout = sum(timeout)
        response = _hosted_request(
            self.endpoint, request.method, request.url, _budget(timeout or discovery_budget()),
            headers=dict(request.headers), data=request.body, stream=kwargs.get("stream", False),
        )
        return requests.hooks.dispatch_hook("response", request.hooks, response, **kwargs)


def release_session(endpoint):
    # Keep release Bearer headers out of the SDK's shared platform session and
    # keep concurrently executing client requests from changing each other's headers.
    if getattr(_sessions, "session", None) is None or _sessions.session.endpoint != endpoint:
        session = _ReleaseSession()
        session.endpoint = endpoint
        session.hooks["response"].append(lambda response, *args, **kwargs: note_runtime_signal(response))
        _sessions.session = session
    return _sessions.session


# Answers that can mean the API's runtime changed under a kept descriptor: a refused
# DataSource or runtime (409), dialect (422) or size (413), or an API that is
# unavailable or reconfiguring (503). Any of them drops it (MetaTables #106).
RUNTIME_SIGNALS = frozenset({409, 413, 422, 503})


def note_runtime_signal(response):
    if response.status_code in RUNTIME_SIGNALS:
        from metatables.client.runtime_context import forget_runtime_context
        forget_runtime_context()


# Answers that say the API could not be reached or was busy, not that it refused the request.
UNAVAILABLE = frozenset({429, 502, 503, 504})
RESEND_ATTEMPTS = 3
RESEND_DELAY = 1.0  # seconds before the second attempt; it doubles
_now, _pause = time.monotonic, time.sleep


def resend_unanswered(request, *, time_out=None, **kwargs):
    """Send a request again while its answer is lost (MetaTables #189).

    The proxy in front of a hosted API can drop a request that the API still finishes, and
    answer 502 itself. So this is only for requests the API answers the same when it has
    already done the work. ``request`` is ``make_request``. The last answer is returned, for
    the caller to raise with the API's own detail; a proxy's HTML page raises here, named. A
    request that used all its time is not sent again.
    """
    allowed = DEFAULT_TIMEOUT if time_out is None else time_out
    resend_before = _now() + _budget(sum(allowed) if isinstance(allowed, tuple) else allowed)
    for attempt in range(1, RESEND_ATTEMPTS + 1):
        response = request(time_out=time_out, **kwargs)
        # The SDK reports a request that got no answer as a 500 with this code.
        lost = getattr(response, "code", None) == "expired"
        if not lost and response.status_code not in UNAVAILABLE:
            return response
        delay = max(RESEND_DELAY * 2 ** (attempt - 1), _retry_after(response))
        if attempt == RESEND_ATTEMPTS or _now() + delay >= resend_before:
            break
        logger.warning(
            "%s %s %s; sending it again (%s of %s).", kwargs["r_type"], urlsplit(kwargs["url"]).path,
            "got no answer" if lost else f"answered HTTP {response.status_code}", attempt + 1, RESEND_ATTEMPTS)
        _pause(delay)
    if "text/html" in (response.headers.get("Content-Type") or "").lower():
        raise ServerError(
            "The MetaTables API did not answer; a proxy in front of it answered with an HTML page. "
            f"The request was sent {attempt} time{'s' if attempt > 1 else ''}.", response=response)
    return response


def _retry_after(response) -> float:
    """The seconds ``Retry-After`` asks to wait, as a number or a date; 0 without a usable one."""
    value = response.headers.get("Retry-After")
    if not value:
        return 0.0
    try:
        return float(value)
    except ValueError:
        try:
            return (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return 0.0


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
    hosted = _is_hosted(endpoint, url)
    if hosted:
        limit = _budget(limit)
    deadline = started + remaining_seconds(limit)
    # The deadline a failure reports: a paged read's whole collection when that is what bounds
    # this request (MetaTables #147), else the request's own.
    began = operation_started.get() if deadline < started + limit else None
    window = (started, deadline) if began is None else (began, operation_deadline.get())
    refreshed = False
    failure = None  # the last attempt's client-side error, chained into a deadline error
    session = None if hosted else _data_session(s)
    attempts = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if failure is not None:
                raise TransferDeadlineError(_client_failure_message(failure, url, payload, window)) from failure
            raise TransferDeadlineError("transfer_deadline_exceeded")
        if not hosted and loaders is not None:
            session.headers.update(loaders.refresh_headers(session=session))
        attempts += 1
        request = dict(payload or {})
        # One attempt is one span, open until its body is read (ADR 0033).
        try:
            if hosted:
                response = _hosted_request(endpoint, r_type, url, remaining, stream=True, **request)
            else:
                response = session.request(
                    r_type, url, **request, timeout=Timeout(connect=min(5, remaining), read=remaining, total=remaining),
                    stream=True, allow_redirects=False,
                )
            # Count decoded bytes as they arrive, including chunked responses.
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
        except (requests.RequestException, ReleaseColdStartTimeoutError, ReleaseRequestTimeoutError) as exc:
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
            if not hosted and response.status_code == 401 and not refreshed and loaders is not None:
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
            delay = max(delay, _retry_after(response))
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
    """This thread's session for local data requests, carrying only the caller session's state.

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
    what = "timed out" if isinstance(failure, (requests.Timeout, TimeoutError)) else "failed"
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
