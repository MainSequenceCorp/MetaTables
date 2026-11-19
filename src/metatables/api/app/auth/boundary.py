"""Shared request admission for hosted callers and local SDK identity."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

from fastapi import Depends, HTTPException, Request

from metatables.api.app.auth.team_membership import request_max_age, team_checker
from metatables.api.app.runtime import RuntimeState
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.request_timing import phase, thread_started

# A call an application makes for a person may read only: safe methods, and these
# POST routes, whose SQL and row reads run in read-only transactions (ADR 0020).
DELEGATED_READ_POSTS = frozenset({"/meta-tables/run-query/", "/meta-tables/{table_uid}/read/"})


@dataclass(frozen=True)
class AdmittedCaller:
    user_uid: UUID
    environment_uid: UUID | None = None
    active_team_uids: frozenset[UUID] = frozenset()
    is_admin: bool = False
    check_teams: Callable[[float | None], frozenset[UUID]] | None = field(
        default=None, compare=False, repr=False)
    check_workload: Callable[[], bool] | None = field(default=None, compare=False, repr=False)
    check_branch: Callable[[bool], UUID | None] | None = field(default=None, compare=False, repr=False)


def identity_checkers(request: Request, uid: str) -> tuple[Callable[[], bool], Callable[[bool], UUID | None]]:
    """Ask the platform, when first needed, whether ``uid`` is a workload User and which
    code repository branch it is declared on (ADR 0029).

    Both are fixed for the life of a User, so this pod keeps the answer for a day. A branch
    matters to access checks only once a binding names one: until then the branch check
    answers None without asking, unless ``required``. A failed read fails the request.
    """
    from metatables.api.app.auth.team_membership import grant_branches

    state: RuntimeState = request.app.state.runtime
    answer: list[tuple[bool, UUID | None]] = []

    def identity() -> tuple[bool, UUID | None]:
        if not answer:
            from metatables.api.backend.integrations.platform_principals import (
                PrincipalUnavailable,
                caller_identity,
            )
            try:
                answer.append(state.caller_identity_cache.get(UUID(uid), lambda: caller_identity(UUID(uid))))
            except PrincipalUnavailable as exc:
                raise HTTPException(503, "The caller's platform identity is unavailable.") from exc
        return answer[0]

    def branch(required: bool = False) -> UUID | None:
        if not required and not grant_branches(request):
            return None
        return identity()[1]

    return (lambda: identity()[0]), branch


def local_operator_is_admin(state: RuntimeState) -> bool:
    """Local mode serves only its operator's own SQLite runtime, so they administer it
    whatever their platform admin flag. Developer mode keeps the platform's flag."""
    return state.config.local_mode


def admit_request(request: Request) -> AdmittedCaller:
    # The first dependency of nearly every route: the request's first step on a route thread.
    thread_started()
    with phase("admission"):
        return _admitted_caller(request)


def _admitted_caller(request: Request) -> AdmittedCaller:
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
            state.identity.user_uid, lambda: sdk_actor_facts(state.identity.user_uid),
        )
        return AdmittedCaller(
            user_uid=state.identity.user_uid, active_team_uids=teams,
            is_admin=local_operator_is_admin(state) or admin,
            environment_uid=UUID(environment_uid) if environment_uid else None,
        )
    caller = logged_user()
    # The verified assertion's target, recorded by the SDK request identity.
    environment_uid = getattr(request.state, "organization_environment_uid", None)
    environment_uid = UUID(environment_uid) if environment_uid else None
    from mainsequence.client import User
    requester = User.get_requester()
    if requester is not None:
        # The person the calling application works for (ADR 0020): their own grants,
        # never the admin flag, and reads only, so nobody reads more through an Agent.
        route = getattr(request.scope.get("route"), "path", None)
        if request.method not in {"GET", "HEAD", "OPTIONS"} and route not in DELEGATED_READ_POSTS:
            raise HTTPException(403, "A call made for a person by another application can only read.")
        check = team_checker(request, requester)
        return AdmittedCaller(
            user_uid=UUID(requester.uid), environment_uid=environment_uid,
            active_team_uids=check(request_max_age(request)), check_teams=check,
        )
    # The assertion no longer lists teams: ask about the teams MetaTables grants name.
    check = team_checker(request, caller)
    check_workload, check_branch = identity_checkers(request, caller.uid)
    return AdmittedCaller(
        user_uid=UUID(caller.uid), is_admin=caller.is_organization_admin,
        active_team_uids=check(request_max_age(request)), check_teams=check,
        environment_uid=environment_uid, check_workload=check_workload, check_branch=check_branch,
    )


def logged_user():
    """Return the caller that the SDK request identity verified for this request.

    The SDK verifies the platform-signed caller assertion once, before any route
    runs, and answers missing or invalid proof itself. The assertion carries the
    caller's admin flag; team membership is asked of the platform on demand (SDK
    #225). Admission admits people and workload Users alike. When no caller is bound, for
    example on a hosted API started without the platform's trust configuration,
    admission fails; there is no header or process-account fallback.
    """
    from mainsequence.client import RequestIdentityError, User
    try:
        return User.get_logged_user()
    except RequestIdentityError:
        raise HTTPException(status_code=401, detail="Caller assertion is required.") from None


def missing_platform_facts(identity) -> list[str]:
    """Name the admin and Team facts that an SDK User response left out."""
    return [name for name in ("is_organization_admin", "active_team_uids")
            if getattr(identity, name, None) is None]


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
                             active_team_uids=caller.active_team_uids, is_admin=caller.is_admin,
                             check_teams=caller.check_teams, check_workload=caller.check_workload,
                             check_branch=caller.check_branch)


def require_admin(caller: AdmittedCaller = Depends(admit_request)) -> AdmittedCaller:
    if not caller.is_admin:
        raise HTTPException(403, "Application administration requires platform admin access.")
    return caller


def require_admin_actor(actor: TrustedActorFacts = Depends(trusted_actor_facts)) -> TrustedActorFacts:
    if not actor.user_active or not actor.is_admin:
        raise HTTPException(403, "Application administration requires platform admin access.")
    return actor


def sdk_actor_facts(user_uid: UUID):
    """Fetch the developer's current facts when the runtime cache is missing or expired."""
    from mainsequence.client.models_user import User
    try:
        identity = User.get_authenticated_user_details()
        if identity.is_active is not True or UUID(identity.uid) != user_uid:
            raise ValueError("Caller identity is inactive or changed.")
        return platform_facts(identity)
    except Exception as exc:
        raise HTTPException(503, "Current platform identity facts are unavailable.") from exc
