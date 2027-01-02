"""Team membership of hosted callers, asked of the platform on demand (SDK #225).

The caller assertion no longer carries a team list. MetaTables asks the platform,
with ``in_teams()``, about the only teams that can matter here: the teams its own
namespace and table grants name. How old an answer may be depends on what the
request does:

- reads reuse an answer for a day (Jose, 2026-10-15): a person removed from a team
  can keep reading through that team's grants for up to 24 hours;
- data and SQL writes accept an answer at most a minute old;
- issuing migration credentials, deleting tables, finalizing and changing
  permissions always ask the platform now;
- a registration that would be refused asks the platform now before it refuses (#80).

Asking now also rereads which teams the grants name, so a team granted on another
API pod counts at once (#81).
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from uuid import UUID

from fastapi import HTTPException, Request
from sqlalchemy import event, select, union
from sqlalchemy.orm import Session

from metatables.api.backend.persistence.models import MetaTableGrant, NamespaceGrant

TEAM_MEMBERSHIP_CACHE_SECONDS = 24 * 60 * 60
# Routes whose effect a stale "member" answer must never authorize.
FRESH_ROUTES = frozenset({
    ("POST", "/meta-tables/{table_uid}/migration-connection/"),
    ("POST", "/meta-tables/finalize-managed/"),
    ("DELETE", "/meta-tables/{table_uid}/"),
    ("POST", "/meta-tables/{table_uid}/delete-with-cascade/"),
    ("POST", "/time-index-meta-tables/{table_uid}/delete-after-date/"),
    ("POST", "/meta-tables/{uid}/access/changes/"),
    ("POST", "/namespaces/{uid}/access/changes/"),
    ("POST", "/namespaces/{uid}/access/owning-branch/"),
    ("POST", "/namespaces/branch-access/"),
})

_grant_changes = itertools.count()
_grant_generation = 0


def _grants_flushed(session: Session, _context) -> None:
    if any(isinstance(row, (NamespaceGrant, MetaTableGrant))
           for row in (*session.new, *session.dirty, *session.deleted)):
        session.info["grant_teams_changed"] = True


def _grants_committed(session: Session) -> None:
    global _grant_generation
    if session.info.pop("grant_teams_changed", False):
        _grant_generation = next(_grant_changes) + 1


event.listen(Session, "after_flush", _grants_flushed)
event.listen(Session, "after_commit", _grants_committed)
event.listen(Session, "after_rollback", lambda session: session.info.pop("grant_teams_changed", None))


def grant_teams(request: Request, *, fresh: bool = False) -> frozenset[str]:
    """The teams this catalog's grants name; none before a catalog is active.

    ``fresh`` rereads them from the catalog and refreshes this pod's copy: another
    pod may have granted a team since this one cached its set (#81).
    """
    from metatables.api.app.auth.local_actor import active_catalog_factory

    factory = active_catalog_factory(request.app)
    if factory is None:
        return frozenset()

    def load() -> frozenset[str]:
        query = union(
            select(NamespaceGrant.principal_uid).where(NamespaceGrant.principal_kind == "team"),
            select(MetaTableGrant.principal_uid).where(MetaTableGrant.principal_kind == "team"),
        )
        with factory() as session:
            return frozenset(str(uid) for uid in session.scalars(query))

    cache, generation = request.app.state.runtime.grant_teams, _grant_generation
    try:
        if not fresh:
            return cache.get(generation, load)
        teams = load()
    except Exception as exc:
        raise HTTPException(503, "MetaTables catalog is unavailable.") from exc
    cache.seed(generation, teams, expires_at=cache.clock() + cache.ttl)
    return teams


def grant_branches(request: Request) -> frozenset[str]:
    """The code repository branches this catalog's grants name (ADR 0029); none before a
    catalog is active. Other pods see a new branch binding within ``GRANT_TEAMS_SECONDS``,
    the pod that wrote it at once."""
    from metatables.api.app.auth.local_actor import active_catalog_factory

    factory = active_catalog_factory(request.app)
    if factory is None:
        return frozenset()

    def load() -> frozenset[str]:
        query = union(
            select(NamespaceGrant.principal_uid).where(NamespaceGrant.principal_kind == "branch"),
            select(MetaTableGrant.principal_uid).where(MetaTableGrant.principal_kind == "branch"),
        )
        with factory() as session:
            return frozenset(str(uid) for uid in session.scalars(query))

    try:
        return request.app.state.runtime.grant_branches.get(_grant_generation, load)
    except Exception as exc:
        raise HTTPException(503, "MetaTables catalog is unavailable.") from exc


def team_checker(request: Request, person) -> Callable[[float | None], frozenset[UUID]]:
    """Ask which of the grant teams ``person`` belongs to, no older than ``max_age``.

    ``None`` reuses the day-long answer. ``0`` asks the platform now, at most once per
    request, about the teams the catalog's grants name now. Failures fail the request
    and are never read as "not a member".
    """
    teams: frozenset[str] | None = None
    fresh: frozenset[UUID] | None = None

    def ask(max_age: float | None) -> frozenset[UUID]:
        if not teams:
            return frozenset()
        try:
            members = person.in_teams(teams, max_age_seconds=max_age)
        except Exception as exc:
            raise HTTPException(503, "Team membership is unavailable.") from exc
        return frozenset(UUID(uid) for uid in members)

    def check(max_age: float | None) -> frozenset[UUID]:
        nonlocal teams, fresh
        if max_age == 0:
            if fresh is None:
                teams = grant_teams(request, fresh=True)
                fresh = ask(0)
            return fresh
        if teams is None:
            teams = grant_teams(request)
        return ask(max_age)

    return check


def request_max_age(request: Request) -> float | None:
    route = getattr(request.scope.get("route"), "path", None)
    return 0 if (request.method, route) in FRESH_ROUTES else None
