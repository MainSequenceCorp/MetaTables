"""Inputs and decisions for application-owned MetaTable object grants.

The HTTP boundary derives identity from a verified hosted caller assertion or
the authenticated local SDK session. Team membership and administration facts are platform-owned; grants are local.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from uuid import UUID

# A write acts on a team membership answer at most this old (SDK #225).
WRITE_MEMBERSHIP_MAX_AGE_SECONDS = 60


@dataclass(frozen=True)
class TrustedActorFacts:
    user_uid: UUID
    user_active: bool
    active_team_uids: frozenset[UUID]
    is_admin: bool = False
    # Asks the platform again with a maximum answer age; None outside hosted requests.
    check_teams: Callable[[float | None], frozenset[UUID]] | None = field(
        default=None, compare=False, repr=False)
    # Asks the platform whether the caller is a workload User; None means a person.
    check_workload: Callable[[], bool] | None = field(default=None, compare=False, repr=False)


def is_workload(actor: TrustedActorFacts) -> bool:
    """Workloads use access but never manage it (ADR 0024); asked only where that matters."""
    return actor.check_workload is not None and actor.check_workload()


def allowing(actor: TrustedActorFacts,
             allowed: Callable[[TrustedActorFacts], bool]) -> TrustedActorFacts | None:
    """The actor ``allowed`` accepts, or None. Before refusing, asks the platform for the
    actor's current Team membership: an answer up to a day old must not keep refusing
    someone just added to a Team (#80). Accepted requests keep the cached answer."""
    if allowed(actor):
        return actor
    if actor.check_teams is None:
        return None
    teams = actor.check_teams(0)
    if teams == actor.active_team_uids:
        return None
    current = replace(actor, active_team_uids=teams)
    return current if allowed(current) else None


def current_team_facts(actor: TrustedActorFacts, *, write: bool) -> TrustedActorFacts:
    """The actor for one SQL admission: a write's teams at most a minute old, and at
    most one fresh check however often the admission repeats."""
    if actor.check_teams is None:
        return actor
    ask, fresh = actor.check_teams, []

    def check(max_age: float | None) -> frozenset[UUID]:
        if max_age != 0:
            return ask(max_age)
        if not fresh:
            fresh.append(ask(0))
        return fresh[0]

    teams = check(WRITE_MEMBERSHIP_MAX_AGE_SECONDS) if write else actor.active_team_uids
    return replace(actor, active_team_uids=teams, check_teams=check)
