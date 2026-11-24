"""Effective storage is selected by the API for every MetaTables client."""

from __future__ import annotations

import os
import threading
import time

from metatables.client.endpoint import (
    ApiEndpoint,
    discovery_budget,
    pin_api_endpoint,
    resolve_api_endpoint,
)
from metatables.contracts.runtime import RuntimeContext

# Answers while the API restarts, wakes, or cannot yet verify callers, such as the
# SDK's 503 when the platform's caller keys are unavailable.
_UNAVAILABLE = frozenset({502, 503, 504})
_FIRST_RETRY_DELAY = 0.5
_MAX_RETRY_DELAY = 5.0

# A hosted API's descriptor, per endpoint, for this process (MetaTables #106).
_lock = threading.Lock()
_kept: dict[ApiEndpoint, RuntimeContext] = {}


def _after_fork():
    global _lock, _kept
    _lock, _kept = threading.Lock(), {}


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


@pin_api_endpoint
def get_runtime_context(*, refresh: bool = False) -> RuntimeContext:
    """The selected API's runtime descriptor: its DataSource, SQL dialect and transfer limits.

    A hosted API's descriptor is kept for the process, per endpoint, so a row
    operation is one request. It changes only when the API is redeployed, and the
    API checks the DataSource and dialect of every operation, so a changed runtime
    is refused, never silently used: any answer that can mean a change (see
    ``forget_runtime_context``) drops the kept descriptor and the next operation
    asks again. ``refresh`` asks now. A loopback development API is asked every
    time: Settings, a branch switch or a local reset change its runtime without
    changing its URL. A new endpoint, an endpoint reset and a forked process start
    empty.
    """
    endpoint = resolve_api_endpoint()
    kept = endpoint.release_uid is not None
    if kept and not refresh:
        with _lock:
            context = _kept.get(endpoint)
        if context is not None:
            return context
    context = _fetch()
    if kept:
        with _lock:
            # An endpoint reset or a new Environment never selects older endpoints again.
            for old in [old for old in _kept if old != endpoint]:
                del _kept[old]
            _kept[endpoint] = context
    return context


def forget_runtime_context() -> None:
    """Drop every kept descriptor; the next operation asks its API again."""
    with _lock:
        _kept.clear()


def _fetch() -> RuntimeContext:
    from mainsequence.client.exceptions import raise_for_response
    from mainsequence.client.utils import make_request

    from metatables.models.base import _MetaTablesBaseObjectOrm

    class RuntimeResource(_MetaTablesBaseObjectOrm):
        ENDPOINT = "runtime-context/"

    # The GET is read-only; the discovery budget decides whether another one is
    # sent, never how long one may take. The last answer keeps the server's detail.
    deadline = time.monotonic() + discovery_budget()
    delay = _FIRST_RETRY_DELAY
    while True:
        response = make_request(
            s=RuntimeResource.build_session(),
            loaders=RuntimeResource.LOADERS,
            r_type="GET",
            url=RuntimeResource.get_object_url(),
            payload={"params": {"transfer_contract": 1}},
        )
        if response.status_code not in _UNAVAILABLE or time.monotonic() + delay >= deadline:
            break
        time.sleep(delay)
        delay = min(delay * 2, _MAX_RETRY_DELAY)
    raise_for_response(response)
    context = RuntimeContext.model_validate(response.json())
    context.require_data_source_uid()
    return context
