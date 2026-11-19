"""Platform directory access exclusively through supported SDK models.

Every read answers with what the request's caller may see. A hosted request reads
inside the SDK's ``reads_as_caller()``, which presents the caller assertion the
request arrived with; the API's own workload User would otherwise see almost no
one. Local and developer runtimes install no request identity: their SDK session
already belongs to the developer, so their reads run unchanged.
"""
import logging
from contextlib import contextmanager
from uuid import UUID

from mainsequence.client.models_user import Team, User

logger = logging.getLogger(__name__)

SEARCH_LIMIT = 50


class PrincipalUnavailable(ValueError):
    pass


class DirectoryUser(User):
    """A User row with its workload's code repository branch (ADR 0029).

    The platform returns the branch and repository UIDs on every workload row, next to
    ``job_uid``; this SDK release's ``User`` does not declare them yet and would drop them.
    """

    code_repository_branch_uid: str | None = None
    code_repository_uid: str | None = None


def workload_branch(user):
    """The code repository branch a workload User is declared on; None for a person or an
    external workload."""
    branch = getattr(user, "code_repository_branch_uid", None) if is_workload(user) else None
    return UUID(str(branch)) if branch else None


def caller_identity(uid):
    """Whether User ``uid`` is a workload, and its branch, read as the caller.

    Both are fixed for the life of a User, so an answer can be kept. A failed read raises
    and is never read as "a person" or "no branch".
    """
    user = validate_principal("user", uid)
    return is_workload(user), workload_branch(user)


@contextmanager
def caller_directory():
    from mainsequence.client import RequestIdentityError
    try:
        User.get_logged_user()
        hosted = True
    except RequestIdentityError:
        hosted = False
    if not hosted:
        yield
        return
    from mainsequence.server.fastapi import reads_as_caller
    with reads_as_caller():
        yield


def validate_principal(kind, uid):
    """Resolve a principal the caller can see; a workload row says whether the caller manages it."""
    try:
        model = DirectoryUser if kind == "user" else Team
        with caller_directory():
            value = model.get_by_uid(str(uid))
        if UUID(str(value.uid)) != uid or value.is_active is not True:
            raise ValueError
        return value
    except Exception as exc:
        raise PrincipalUnavailable("Principal is unavailable in the platform directory.") from exc


def workloads_managed_by_caller(uids):
    """Which of workload Users ``uids`` the caller manages, active or not, in one read.

    The platform answers ``managed_by_caller`` on workload rows read as the caller. A
    workload the caller cannot see is not managed, and a failed read answers none: this
    only ever adds access.
    """
    uids = sorted({str(uid) for uid in uids})
    if not uids:
        return frozenset()
    try:
        with caller_directory():
            rows = list(User.iter_filter(uid__in=uids, identity_type="workload"))
    except Exception:
        logger.exception("Platform workload lookup failed")
        return frozenset()
    return frozenset(UUID(str(row.uid)) for row in rows
                     if is_workload(row) and getattr(row, "managed_by_caller", None) is True)


# A workload User is labelled by the workload it runs: its name when the caller can view
# that workload, otherwise its kind and UID (ADR 0002).
WORKLOAD_KINDS = (("agent_uid", "Agent"), ("resource_release_uid", "Release"), ("job_uid", "Job"))


def is_workload(user):
    return getattr(user, "identity_type", None) == "workload"


def user_candidate(user):
    if is_workload(user):
        kind, workload = next(((kind, getattr(user, field)) for field, kind in WORKLOAD_KINDS
                               if getattr(user, field, None)), (None, None))
        if user.workload_name:
            name = f"{user.workload_name} ({kind} workload)" if kind else f"{user.workload_name} (workload)"
        else:
            name = f"{kind} {workload} (workload)" if kind else f"Workload {user.uid}"
        return {"uid": str(user.uid), "name": name, "email": None, "identity_type": "workload",
                "managed_by_caller": getattr(user, "managed_by_caller", None) is True}
    name = " ".join(filter(None, [getattr(user, "first_name", None), getattr(user, "last_name", None)])).strip()
    return {"uid": str(user.uid), "name": name or user.username or user.email or "Unavailable user",
            "email": user.email, "identity_type": "person"}


def team_candidate(team):
    return {"uid": str(team.uid), "name": team.name}


def _principals(max_items=None, **filters):
    # Workload Users are listed only on request (ADR-0048 section 7). A platform
    # that ignores the filter returns people, which are kept out by identity type.
    with caller_directory():
        users = {str(u.uid): u for u in User.iter_filter(max_items=max_items, **filters)}
        workloads = User.iter_filter(max_items=max_items, identity_type="workload", **filters)
        users.update((str(u.uid), u) for u in workloads if is_workload(u))
        teams = Team.iter_filter(max_items=max_items, is_active=True, **filters)
        return ([user_candidate(u) for u in users.values() if u.is_active],
                [team_candidate(t) for t in teams if t.is_active])


def directory_candidates():
    # Directory failure must never authorize submitted principals.
    try:
        return _principals()
    except Exception:
        logger.exception("Platform principal directory is unavailable")
        return [], []


def search_principals(text):
    """People by email or name, workloads by their Job, release or Agent name, and Teams."""
    return _principals(max_items=SEARCH_LIMIT, search=text)


def granted_workload_candidates(uids):
    """Name granted workload Users that the caller cannot list.

    The platform resolves any workload User by UID for its own members, so a
    workload granted by UID is named even when the caller cannot view its workload.
    A person outside the caller's directory stays unnamed, as before.
    """
    found = []
    for uid in uids:
        try:
            with caller_directory():
                user = User.get_by_uid(str(uid))
        except Exception:
            continue
        if is_workload(user) and user.is_active:
            found.append(user_candidate(user))
    return found


def describe_user(uid):
    """One User as the caller sees it in the platform directory, or None when it cannot."""
    try:
        with caller_directory():
            user = User.get_by_uid(str(uid))
        return user_candidate(user) if UUID(str(user.uid)) == uid else None
    except Exception:
        logger.exception("Platform user lookup failed")
        return None


def readable_teams(team_uids):
    """Name and members of each Team the caller can see; Teams it cannot see are returned apart."""
    teams, unreadable = {}, []
    for uid in team_uids:
        try:
            with caller_directory():
                team = Team.get_by_uid(str(uid))
            teams[uid] = {"name": team.name,
                          "members": {str(m if isinstance(m, str) else m.uid) for m in team.members}}
        except Exception:
            unreadable.append(uid)
    return teams, unreadable


def team_member_uids(team_uids):
    """Members of each Team the caller can see; Teams it cannot see are returned apart."""
    teams, unreadable = readable_teams(team_uids)
    return {uid: team["members"] for uid, team in teams.items()}, unreadable


def caller_team_memberships(team_uids, local_teams=frozenset()):
    """Which of ``team_uids`` the caller belongs to, asked of the platform now.

    Outside a hosted request the local SDK identity's Teams answer. A failure fails
    the request; it is never read as "not a member".
    """
    from mainsequence.client import RequestIdentityError
    team_uids = [UUID(str(uid)) for uid in team_uids]
    if not team_uids:
        return frozenset()
    try:
        caller = User.get_logged_user()
    except RequestIdentityError:
        return frozenset(uid for uid in team_uids if uid in local_teams)
    return frozenset(UUID(uid) for uid in caller.in_teams([str(uid) for uid in team_uids], max_age_seconds=0))
