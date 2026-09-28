"""Shared request admission for hosted assertions and local SDK identity."""

from __future__ import annotations

from dataclasses import dataclass, replace
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.app.auth.caller_assertions import (
    ASSERTION_HEADER,
    AuthenticatedCaller,
    CallerAssertionUnavailable,
    InvalidCallerAssertion,
    configured_verifier,
)
from api.app.auth.local_actor import catalog_session
from api.app.runtime import RuntimeState
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.actor_membership import (
    ActorMembershipRepository,
    MissingEnvironmentPolicy,
)


@dataclass(frozen=True)
class AdmittedCaller:
    user_uid: UUID
    environment_uid: UUID
    hosted_assertion: AuthenticatedCaller | None = None


def admit_request(request: Request) -> AdmittedCaller:
    state: RuntimeState = request.app.state.runtime
    if state.config.local_mode:
        if state.identity is None:
            raise HTTPException(status_code=503, detail="Local SDK identity is unavailable.")
        return AdmittedCaller(
            user_uid=state.identity.user_uid,
            environment_uid=state.identity.environment_uid,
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
        environment_uid=UUID(caller.environment_uid),
        hosted_assertion=caller,
    )


def trusted_actor_facts(
    request: Request,
    caller: AdmittedCaller = Depends(admit_request),
    session: Session = Depends(catalog_session),
) -> TrustedActorFacts:
    """Use authenticated SDK scope locally and catalog admission when hosted."""
    state: RuntimeState = request.app.state.runtime
    organization_uid = None
    if state.config.local_mode:
        if state.identity is None:
            raise HTTPException(status_code=503, detail="Local SDK identity is unavailable.")
        organization_uid = state.identity.organization_uid
    try:
        actor = ActorMembershipRepository(session).resolve_actor(
            environment_uid=caller.environment_uid,
            user_uid=caller.user_uid,
            authenticated_organization_uid=organization_uid,
        )
    except CatalogInvariantError as exc:
        raise HTTPException(status_code=403, detail="Local SDK Organization does not match catalog.") from exc
    except (MissingEnvironmentPolicy, SQLAlchemyError) as exc:
        raise HTTPException(status_code=503, detail="MetaTables catalog is unavailable.") from exc
    if actor is None:
        raise HTTPException(status_code=403, detail="No MetaTables access in this Organization.")
    return replace(actor, scope_kind="local_workspace") if state.workspace is not None else actor
