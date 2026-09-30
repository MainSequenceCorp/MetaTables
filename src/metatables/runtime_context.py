"""Effective storage is selected by the API for every MetaTables client."""

from __future__ import annotations

import json

from metatables.runtime_contract import HostedEnvironment, RuntimeContext

SOURCE_HEADER = "X-MetaTables-Git-Source"


def local_source_descriptor() -> dict[str, str]:
    from mainsequence.code_repository_context import validate_git_source_context

    source = validate_git_source_context()
    return {
        name: str(getattr(source, name))
        for name in (
            "repository_root",
            "canonical_repository_identity",
            "repository_branch",
            "repository_ref",
            "commit_sha",
        )
    }


def local_source_header() -> str:
    return json.dumps(local_source_descriptor(), sort_keys=True, separators=(",", ":"))



from metatables.endpoint import pin_api_endpoint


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
    if context.data_source is None or context.data_source_error:
        raise RuntimeError(
            "The MetaTables API has no usable DataSource setting. Configure it in the application's Settings page."
        )
    if context.git_source is not None and context.git_source != local_source_descriptor():
        raise RuntimeError(
            "Local API Git source changed; restart the API and client for this workspace."
        )
    return context
