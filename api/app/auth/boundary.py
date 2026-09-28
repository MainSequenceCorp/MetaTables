"""Shared request admission for hosted assertions and local SDK identity."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.app.auth.caller_assertions import (
    ASSERTION_HEADER,
    CallerAssertionUnavailable,
    InvalidCallerAssertion,
    configured_verifier,
)
from api.app.auth.local_actor import catalog_session
from api.app.runtime import RuntimeState
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.actor_membership import ActorMembershipRepository


@dataclass(frozen=True)
class AdmittedCaller:
    user_uid: UUID


def admit_request(request: Request) -> AdmittedCaller:
    state: RuntimeState = request.app.state.runtime
    if state.config.local_mode:
        if state.identity is None:
            raise HTTPException(status_code=503, detail="Local SDK identity is unavailable.")
        return AdmittedCaller(
            user_uid=state.identity.user_uid,
        )
    assertion = request.headers.get(ASSERTION_HEADER)
    if assertion is None:
        raise HTTPException(status_code=401, detail="Caller assertion is required.")
    try:
        caller = configured_verifier().verify(assertion)
    except InvalidCallerAssertion as exc:
        raise HTTPException(status_code=401, detail="Invalid caller assertion.") from exc
    except CallerAssertionUnavailable as exc:
        raise HTTPException(status_code=503, detail="Caller authentication is unavailable.") from exc
    return AdmittedCaller(
        user_uid=UUID(caller.user_uid),
    )


def trusted_actor_facts(
    request: Request,
    caller: AdmittedCaller = Depends(admit_request),
    session: Session = Depends(catalog_session),
) -> TrustedActorFacts:
    """Resolve application grants for an authenticated caller in the connected catalog."""
    try:
        actor = ActorMembershipRepository(session).resolve_actor(
            user_uid=caller.user_uid,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="MetaTables catalog is unavailable.") from exc
    return actor
