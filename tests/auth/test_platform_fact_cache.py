"""Platform lookups are bounded; request callers and catalog grants remain live."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from metatables.api.app.auth import boundary
from metatables.api.app.platform_cache import PLATFORM_FACTS_TTL_SECONDS, PlatformCache
from metatables.api.app.routes.runtime_context import cached_environment
from metatables.api.app.runtime import LocalIdentity, RuntimeConfig, RuntimeState


def hosted_request():
    state = RuntimeState(config=RuntimeConfig(local_mode=False))
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=state)),
                           state=SimpleNamespace(), scope={}, method="GET")


@pytest.fixture
def caller(monkeypatch):
    """The developer's facts; hosted callers' facts arrive with each verified assertion.

    Developer-mode admission keeps the platform's admin flag; Local mode's operator is
    always admin, so it cannot show the flag's expiry."""
    from mainsequence import code_repository_context
    from mainsequence.client.models_user import User

    user, team = uuid4(), uuid4()
    now, calls, proofs = [0.0], [], []
    current = SimpleNamespace(uid=str(user), is_active=True,
                              is_organization_admin=True, active_team_uids=[team])
    def lookup(cls, *args):
        calls.append(args)
        return current
    monkeypatch.setattr(User, "get_authenticated_user_details", classmethod(lookup))
    monkeypatch.setattr(User, "get_logged_user", classmethod(lambda cls: proofs.append(cls)))
    monkeypatch.setattr(code_repository_context, "get_code_repository_context",
                        lambda: SimpleNamespace(organization_environment_uid=None))
    state = RuntimeState(config=RuntimeConfig(local_mode=False, developer_mode=True), identity=LocalIdentity(user),
                         actor_facts_cache=PlatformCache(clock=lambda: now[0]))
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=state)),
                          state=SimpleNamespace())
    return SimpleNamespace(request=req, current=current, calls=calls, proofs=proofs,
                           now=now, team=team, user=user)


def test_facts_last_one_hour_without_sliding_expiry(caller):
    f = caller
    assert PLATFORM_FACTS_TTL_SECONDS == 3600
    first = boundary.admit_request(f.request)
    f.current.active_team_uids = []
    f.current.is_organization_admin = False
    for instant in (1, 60, 1800, 3599):
        f.now[0] = instant
        cached = boundary.admit_request(f.request)
        assert cached == first and cached.is_admin and cached.active_team_uids == {f.team}
    assert len(f.calls) == 1
    f.now[0] = 3600
    fresh = boundary.admit_request(f.request)
    assert not fresh.is_admin and fresh.active_team_uids == frozenset()
    assert len(f.calls) == 2
    assert f.proofs == []  # SDK-session admission never consults request identity.


@pytest.mark.parametrize("failure", ["inactive", "wrong_user", "missing_facts", "unavailable"])
def test_expired_facts_do_not_supply_access_when_refresh_fails(caller, monkeypatch, failure):
    from mainsequence.client.models_user import User

    f = caller
    assert boundary.admit_request(f.request).is_admin
    f.now[0] = 3600
    if failure == "inactive":
        f.current.is_active = False
    elif failure == "wrong_user":
        f.current.uid = str(uuid4())
    elif failure == "missing_facts":
        f.current.active_team_uids = None
    else:
        def unavailable(cls, *args):
            raise RuntimeError("private diagnostics")
        monkeypatch.setattr(User, "get_authenticated_user_details", classmethod(unavailable))
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            boundary.admit_request(f.request)
        assert error.value.status_code == 503
        assert "private diagnostics" not in error.value.detail


def test_runtime_replacement_does_not_reuse_another_runtimes_facts(caller):
    f = caller
    assert boundary.admit_request(f.request).is_admin
    f.current.is_organization_admin = False
    f.request.app.state.runtime = replace(f.request.app.state.runtime, actor_facts_cache=PlatformCache())
    assert not boundary.admit_request(f.request).is_admin
    assert len(f.calls) == 2


def test_hosted_admin_comes_from_the_assertion_and_teams_from_membership_checks(monkeypatch):
    """A workload User is never in the platform User directory (MetaTables #37); its
    teams are asked of the platform, only for the teams MetaTables grants name (SDK #225)."""
    from mainsequence.client import RequestIdentityError
    from mainsequence.client.models_user import User

    from metatables.api.app.auth import team_membership

    def lookup(cls, *args, **kwargs):
        pytest.fail("Hosted admission must not look up the caller")
    monkeypatch.setattr(User, "get_by_uid", classmethod(lookup))
    monkeypatch.setattr(User, "get_authenticated_user_details", classmethod(lookup))
    workload, team, other = uuid4(), uuid4(), uuid4()
    granted = frozenset({str(team), str(other)})
    monkeypatch.setattr(team_membership, "grant_teams", lambda request, fresh=False: granted)
    asked = []

    class Caller:
        uid, is_organization_admin = str(workload), True

        def in_teams(self, teams, *, max_age_seconds=None):
            asked.append((frozenset(teams), max_age_seconds))
            return frozenset(teams) & {str(team)}

    class Unavailable(Caller):
        def in_teams(self, teams, *, max_age_seconds=None):
            raise RuntimeError("The platform cannot answer.")

    verified = [Caller()]

    def logged_user(cls):
        if verified[0] is None:
            raise RequestIdentityError("No authenticated request user is available.")
        return verified[0]
    monkeypatch.setattr(User, "get_logged_user", classmethod(logged_user))
    monkeypatch.setattr(User, "get_requester", classmethod(lambda cls: None))  # No delegation.
    request = hosted_request()
    caller = boundary.admit_request(request)
    assert (caller.user_uid, caller.active_team_uids, caller.is_admin) == (workload, frozenset({team}), True)
    assert asked == [(granted, None)]
    # A route that must see a removal at once asks the platform now.
    fresh = SimpleNamespace(**{**vars(request), "method": "POST",
                               "scope": {"route": SimpleNamespace(path="/meta-tables/finalize-managed/")}})
    boundary.admit_request(fresh)
    assert asked[-1] == (granted, 0)
    # A failed check fails the request; it never means "not a member".
    verified[0] = Unavailable()
    with pytest.raises(HTTPException) as error:
        boundary.admit_request(request)
    assert error.value.status_code == 503
    verified[0] = None  # No verified caller is bound to the request.
    with pytest.raises(HTTPException) as error:
        boundary.admit_request(request)
    assert error.value.status_code == 401


def test_concurrent_cold_and_expired_requests_share_one_sdk_lookup(caller, monkeypatch):
    f = caller
    original = boundary.sdk_actor_facts
    for instant in (0, 3600):
        f.now[0] = instant
        entered, release, start = Event(), Event(), Barrier(8)
        def load(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            return original(*args, **kwargs)
        monkeypatch.setattr(boundary, "sdk_actor_facts", load)
        def admit():
            start.wait(timeout=5)
            return boundary.admit_request(f.request)
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(admit) for _ in range(8)]
            assert entered.wait(5)
            release.set()
            assert all(result.result(timeout=5).is_admin for result in futures)
        assert len(f.calls) == (1 if instant == 0 else 2)


def test_environment_metadata_is_cached_and_expiry_does_not_preserve_verified_status(monkeypatch):
    from mainsequence.client.models_user import OrganizationEnvironment

    uid, other = uuid4(), uuid4()
    now, calls, available = [0.0], [], [True]
    def lookup(cls, supplied_uid, timeout=None):
        calls.append(supplied_uid)
        if not available[0]:
            raise RuntimeError("private details")
        return SimpleNamespace(uid=supplied_uid, name="Development", is_production=False,
                               required_repository_branch="main")
    monkeypatch.setattr(OrganizationEnvironment, "get_by_uid", classmethod(lookup))
    cache = PlatformCache(clock=lambda: now[0])
    assert cached_environment(cache, uid).status == "verified"
    for _ in range(3):
        assert cached_environment(cache, uid).name == "Development"
    assert cached_environment(cache, other).uid == str(other)
    assert cached_environment(cache, None).status == "not_configured"
    assert calls == [str(uid), str(other)]
    now[0], available[0] = 3600, False
    for _ in range(3):
        assert cached_environment(cache, uid).status == "unavailable"
    assert len(calls) == 5
    # Recovery must be visible immediately, without waiting another cache TTL.
    available[0] = True
    assert cached_environment(cache, uid).status == "verified"
    assert len(calls) == 6
    assert cached_environment(cache, uid).status == "verified"
    assert len(calls) == 6


def test_cache_is_bounded_and_failed_lookup_can_recover():
    cache = PlatformCache(max_entries=2)
    assert cache.get("a", lambda: 1) == 1
    assert cache.get("b", lambda: 2) == 2
    assert cache.get("c", lambda: 3) == 3
    def fail():
        raise RuntimeError("unavailable")
    with pytest.raises(RuntimeError):
        cache.get("a", fail)  # Oldest key was evicted, never served stale.
    assert cache.get("a", lambda: 4) == 4


def test_startup_seed_keeps_its_original_deadline():
    now = [3599.0]
    cache = PlatformCache(clock=lambda: now[0])
    cache.seed("developer", "startup", expires_at=3600)
    assert cache.get("developer", lambda: "refreshed") == "startup"
    now[0] = 3600
    assert cache.get("developer", lambda: "refreshed") == "refreshed"
