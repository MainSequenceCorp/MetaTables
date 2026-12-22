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
    # Asks the platform for the code repository branch a workload caller is declared on
    # (ADR 0029); None, or an answer of None, means no branch. Called with ``True`` it
    # always asks; otherwise it may answer None while no binding names a branch.
    check_branch: Callable[[bool], UUID | None] | None = field(default=None, compare=False, repr=False)

    @property
    def counted_team_uids(self) -> frozenset[UUID]:
        """The caller's Teams whose bindings apply to it. Teams are for people and branches
        for workloads (#182): a workload's Teams count for nothing. Whether the caller is a
        workload is asked only when it is in a Team a binding names."""
        return counted_teams(self, self.active_team_uids)

    @property
    def uncounted_team_uids(self) -> frozenset[UUID]:
        """The caller's Teams whose bindings do not apply to it, shown by ``explain``."""
        return self.active_team_uids - self.counted_team_uids

    @property
    def branch_uid(self) -> UUID | None:
        """The caller's branch for access checks: its branch bindings apply to it, as a
        Team's do to members."""
        return self.check_branch(False) if self.check_branch is not None else None


def own_branch(actor: TrustedActorFacts) -> UUID | None:
    """The caller's code repository branch, always asked of the platform (cached)."""
    return actor.check_branch(True) if actor.check_branch is not None else None


def is_workload(actor: TrustedActorFacts) -> bool:
    """Workloads use access but never manage it (ADR 0024); asked only where that matters."""
    return actor.check_workload is not None and actor.check_workload()


def counted_teams(actor: TrustedActorFacts, teams: frozenset[UUID]) -> frozenset[UUID]:
    """Of ``teams`` the caller is in, those whose bindings apply to it: none for a workload."""
    return frozenset() if teams and is_workload(actor) else teams


def editor_grantee(actor: TrustedActorFacts) -> tuple[str, str, UUID | None]:
    """Whom a refusal says to grant, how, and the caller's branch when it has one (#182).

    Teams are for people and branches for workloads: a workload's role comes from its
    code repository branch, so it survives the workload being recreated. A workload with
    no branch is named itself. The branch is asked of the platform; when that read fails
    the refusal still stands and names the caller.
    """
    caller = str(actor.user_uid)
    if not is_workload(actor):
        return caller, ", directly or through a Team", None
    try:
        branch = own_branch(actor)
    except Exception:
        branch = None
    if branch is None:
        return caller, "", None
    return (f"branch {branch}",
            " (principal kind 'branch'); the role then covers every workload of that branch", branch)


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
