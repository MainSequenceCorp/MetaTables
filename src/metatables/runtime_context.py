"""Effective storage is selected by the API for every MetaTables client."""

from __future__ import annotations

import time

from metatables.endpoint import discovery_budget, pin_api_endpoint
from metatables.runtime_contract import RuntimeContext

# Answers while the API restarts, wakes, or cannot yet verify callers, such as the
# SDK's 503 when the platform's caller keys are unavailable.
_UNAVAILABLE = frozenset({502, 503, 504})
_FIRST_RETRY_DELAY = 0.5
_MAX_RETRY_DELAY = 5.0


@pin_api_endpoint
def get_runtime_context() -> RuntimeContext:
    # No global cache: API restarts, source changes, and process forks must never
    # silently reuse a previous effective source or authorization context.
    from mainsequence.client.exceptions import raise_for_response
    from mainsequence.client.utils import make_request

    from metatables.models import _MetaTablesBaseObjectOrm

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
