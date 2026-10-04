"""Shared request admission for hosted callers and local SDK identity."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException, Request

from metatables.api.app.runtime import RuntimeState
from metatables.api.backend.domain.permission_rules import TrustedActorFacts


@dataclass(frozen=True)
class AdmittedCaller:
    user_uid: UUID
    environment_uid: UUID | None = None
    active_team_uids: frozenset[UUID] = frozenset()
    is_admin: bool = False


def admit_request(request: Request) -> AdmittedCaller:
    state: RuntimeState = request.app.state.runtime
    if state.config.local_mode or state.config.developer_mode:
        if state.identity is None:
            raise HTTPException(status_code=503, detail="Local SDK identity is unavailable.")
        environment_uid = None
        if state.config.developer_mode and not state.config.local_mode:
            from mainsequence.code_repository_context import get_code_repository_context
            context = get_code_repository_context()
            environment_uid = context.organization_environment_uid
        teams, admin = state.actor_facts_cache.get(
            (True, state.identity.user_uid),
            lambda: sdk_actor_facts(state.identity.user_uid, local=True),
        )
        return AdmittedCaller(
            user_uid=state.identity.user_uid, active_team_uids=teams, is_admin=admin,
            environment_uid=UUID(environment_uid) if environment_uid else None,
        )
    user_uid = logged_user_uid()
    teams, admin = state.actor_facts_cache.get(
        (False, user_uid), lambda: sdk_actor_facts(user_uid, local=False),
    )
    # The verified assertion's target, recorded by the SDK request identity.
    environment_uid = getattr(request.state, "organization_environment_uid", None)
    return AdmittedCaller(
        user_uid=user_uid, active_team_uids=teams, is_admin=admin,
        environment_uid=UUID(environment_uid) if environment_uid else None,
    )


def logged_user_uid() -> UUID:
    """Return the caller that the SDK request identity verified for this request.

    The SDK verifies the platform-signed caller assertion once, before any route
    runs, and answers missing or invalid proof itself. When no caller is bound, for
    example on a hosted API started without the platform's trust configuration,
    admission fails; there is no header or process-account fallback.
    """
    from mainsequence.client import RequestIdentityError, User
    try:
        return UUID(User.get_logged_user().uid)
    except RequestIdentityError:
        raise HTTPException(status_code=401, detail="Caller assertion is required.") from None


def platform_facts(identity):
    """Consume facts supplied by SDK User responses for the already verified caller."""
    admin = getattr(identity, "is_organization_admin", None)
    teams = getattr(identity, "active_team_uids", None)
    if type(admin) is not bool or teams is None:
        raise HTTPException(503, "The platform must supply current admin and Team facts.")
    try:
        return frozenset(UUID(str(uid)) for uid in teams), admin
    except (TypeError, ValueError) as exc:
        raise HTTPException(503, "Invalid platform Team facts.") from exc


def trusted_actor_facts(caller: AdmittedCaller = Depends(admit_request)) -> TrustedActorFacts:
    return TrustedActorFacts(user_uid=caller.user_uid, user_active=True,
                             active_team_uids=caller.active_team_uids, is_admin=caller.is_admin)


def require_admin(caller: AdmittedCaller = Depends(admit_request)) -> AdmittedCaller:
    if not caller.is_admin:
        raise HTTPException(403, "Application administration requires platform admin access.")
    return caller


def require_admin_actor(actor: TrustedActorFacts = Depends(trusted_actor_facts)) -> TrustedActorFacts:
    if not actor.user_active or not actor.is_admin:
        raise HTTPException(403, "Application administration requires platform admin access.")
    return actor


def sdk_actor_facts(user_uid: UUID, *, local: bool):
    """Fetch current facts when the runtime cache is missing or expired."""
    from mainsequence.client.models_user import User
    try:
        identity = User.get_authenticated_user_details() if local else User.get_by_uid(str(user_uid))
        if identity.is_active is not True or UUID(identity.uid) != user_uid:
            raise ValueError("Caller identity is inactive or changed.")
        return platform_facts(identity)
    except Exception as exc:
        raise HTTPException(503, "Current platform identity facts are unavailable.") from exc
