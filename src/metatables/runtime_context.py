"""Effective storage is selected by the API for every MetaTables client."""

from __future__ import annotations

from metatables.endpoint import pin_api_endpoint
from metatables.runtime_contract import RuntimeContext


@pin_api_endpoint
def get_runtime_context() -> RuntimeContext:
    # No global cache: API restarts, source changes, and process forks must never
    # silently reuse a previous effective source or authorization context.
    from mainsequence.client.exceptions import raise_for_response
    from mainsequence.client.utils import make_request

    from metatables.models import _MetaTablesBaseObjectOrm

    class RuntimeResource(_MetaTablesBaseObjectOrm):
        ENDPOINT = "runtime-context/"

    response = make_request(
        s=RuntimeResource.build_session(),
        loaders=RuntimeResource.LOADERS,
        r_type="GET",
        url=RuntimeResource.get_object_url(),
        payload={"params": {"transfer_contract": 1}},
    )
    raise_for_response(response)
    context = RuntimeContext.model_validate(response.json())
    context.require_data_source_uid()
    return context
