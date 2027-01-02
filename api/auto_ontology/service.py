"""Auto Ontology's own API, without its web page, behind the platform's identity (ADR 0038).

Auto Ontology expects a trusted gateway in front of it: its web page signs people in, names
them in a header and proves itself with a token. Here MetaTables is the only caller, so this
module is that gateway. It lets in the APIs and Jobs of its own branch and no one else: no
person, and not the Analyst, which answers people. Auto Ontology does not know who may see
which table; the MetaTables API decides that.

Questions, and the AI subscription they use, are answered by ``questions.py``.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from uuid import UUID

from starlette.concurrency import run_in_threadpool

from . import questions
from .database import SERVICE_USER, configure

logger = logging.getLogger("auto_ontology.platform")

REFUSED = (403, "Only the APIs and Jobs of this branch may call Auto Ontology. Search through MetaTables.")
UNAVAILABLE = (503, "The platform did not say who is calling. Try again.")
NO_CHAT = (501, "Auto Ontology answers one question at a time here, at /api/chat/completions.")


# The callers let in before. What a workload is and its branch never change, so the platform
# is asked about each once; a refused caller is asked about again.
_let_in: set[str] = set()


def called_by_this_branch() -> tuple[str, bool]:
    """The caller's uid, and whether it is an API or a Job of this branch."""
    from mainsequence.client.models_user import User
    from mainsequence.code_repository_context import get_code_repository_context

    from metatables.api.backend.integrations.platform_principals import (
        recorded_user,
        workload_branch,
    )

    uid = str(User.get_logged_user().uid)
    if uid in _let_in:
        return uid, True
    branch = get_code_repository_context().code_repository_branch_uid
    user = recorded_user(uid)
    if (branch and user is not None and (user.resource_release_uid or user.job_uid)
            and not user.agent_uid and workload_branch(user) == UUID(str(branch))):
        _let_in.add(uid)
    return uid, uid in _let_in


class Gateway:
    """Check the caller, then sign the request the way Auto Ontology's web page does."""

    def __init__(self, app, caller=called_by_this_branch):
        self.app, self.caller = app, caller

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        refusal = await self.refusal(scope)
        if refusal is not None:
            return await refuse(scope, send, *refusal)
        if questions.serves(scope["path"]):
            return await questions.app(scope, receive, send)
        from auto_ontology.infra.gateway_auth import gateway_headers
        from auto_ontology.server.identity import INTERNAL_USER_HEADER

        signed = {name.lower().encode(): value.encode()
                  for name, value in {**gateway_headers(), INTERNAL_USER_HEADER: SERVICE_USER}.items()}
        headers = [pair for pair in scope["headers"] if pair[0].lower() not in signed]
        await self.app({**scope, "headers": [*headers, *signed.items()]}, receive, send)

    async def refusal(self, scope) -> tuple[int, str] | None:
        try:
            uid, allowed = await run_in_threadpool(self.caller)
        except Exception:
            logger.exception("the caller could not be checked")
            return UNAVAILABLE
        if scope["type"] != "http" or not allowed:
            logger.warning("refused %s, called by %s", scope["path"], uid)
            return REFUSED
        chat = scope["path"].startswith("/api/chat/") and not questions.serves(scope["path"])
        return NO_CHAT if chat else None


async def refuse(scope, send, status: int, detail: str) -> None:
    if scope["type"] == "websocket":
        return await send({"type": "websocket.close", "code": 1008})
    body = json.dumps({"detail": detail}).encode()
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


def create_app():
    configure()
    # Known to this process only: nothing but the gateway above can sign a request.
    os.environ["AUTH_SECRET"] = secrets.token_hex(32)
    from auto_ontology.server.__main__ import create_app as auto_ontology
    from mainsequence.server.fastapi import install_request_identity

    app = auto_ontology()
    questions.prepare()
    app.add_middleware(Gateway)
    install_request_identity(app)  # last, so it runs first and names the caller
    return app
