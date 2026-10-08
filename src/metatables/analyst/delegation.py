"""Hosted Analyst tools read as the person the turn serves (ADR 0020).

Every MetaTables call of a hosted tool goes through the Agent's
``platform_client(delegation="required")``: the platform signs the person into the
call and the API answers with that person's grants. A call that cannot carry the
delegation raises a ``PermissionError`` and is never retried with the Agent's access.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
from collections.abc import Callable, Mapping
from typing import Any

import requests
from requests.structures import CaseInsensitiveDict

from metatables.endpoint import api_release_uid
from metatables.transport import delegated_api

# A release keeps its UID across deployments, so discover it once per process.
_release_uid: list[str] = []


async def call_for_requester(client, function: Callable[..., dict[str, Any]],
                             arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Run a tool in a worker thread, sending its API calls through ``client.call_release``."""
    loop = asyncio.get_running_loop()
    if not _release_uid:
        _release_uid.append(await asyncio.to_thread(api_release_uid))
    release_uid = _release_uid[0]

    def send(method, path, *, params=None, json=None, content=None, timeout=None):
        future = asyncio.run_coroutine_threadsafe(client.call_release(
            release_uid, method, path, params=params, json=json, content=content), loop)
        try:
            answer = future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise requests.Timeout("The MetaTables API did not answer in time.") from None
        except PermissionError:
            raise
        except Exception:
            # Transport errors can carry the request and its headers: never pass them on.
            raise requests.ConnectionError("The MetaTables API did not answer.") from None
        return _response(answer)

    def run():
        with delegated_api(send, release_uid):
            return function(**arguments)

    return await asyncio.to_thread(run)


def _response(answer) -> requests.Response:
    response = requests.Response()
    response.status_code = answer.status_code
    response.reason = answer.reason_phrase
    response.headers = CaseInsensitiveDict(answer.headers)
    response.encoding = answer.encoding
    response._content = answer.content
    return response
