"""The local MetaTables Analyst calls the shared read tools through the client (ADR 0021).

The tools themselves live in ``metatables.analyst.analysis``; the hosted Analyst reaches the
same tools through the API's MCP endpoint instead. The API imports only that module, so
this one, which loads the client, stays out of the API process.
"""

from __future__ import annotations

from typing import Any

from mainsequence.client.exceptions import raise_for_response

from metatables.client.endpoint import get_api_url
from metatables.models import base
from metatables.models.meta_table import MetaTable

# Row reads and SQL go through the bounded data transport, as the client's own calls do.
_DATA_ACTIONS = ("/read/", "/run-query/")


def local_api(method: str, path: str, *, params: dict | None = None, json: Any = None) -> Any:
    """Call the MetaTables API as the developer, through the client's session."""
    payload = {key: value for key, value in (("params", params), ("json", json)) if value is not None}
    request = base.data_request if path.endswith(_DATA_ACTIONS) else base.make_request
    response = request(s=MetaTable.build_session(), loaders=MetaTable.LOADERS, r_type=method,
                       url=get_api_url().rstrip("/") + path, payload=payload)
    if response.status_code != 200:
        raise_for_response(response, payload=payload)
    return response.json()

