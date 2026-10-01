"""There is no independent local Team membership authority."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from metatables.api.app.auth.boundary import AdmittedCaller, platform_facts, trusted_actor_facts
from metatables.api.backend.persistence.models import Base


def test_platform_facts_are_required_and_strict():
    for admin, teams in ((None, []), ("true", []), (True, None), (False, ["bad"])):
        with pytest.raises(HTTPException):
            platform_facts(SimpleNamespace(is_organization_admin=admin, active_team_uids=teams))


def test_membership_comes_from_admitted_platform_facts():
    user, team = uuid4(), uuid4()
    actor = trusted_actor_facts(AdmittedCaller(user_uid=user, active_team_uids=frozenset({team})))
    assert actor.active_team_uids == frozenset({team}) and not actor.is_admin
    assert not trusted_actor_facts(AdmittedCaller(user_uid=user)).active_team_uids
    assert "application_team" not in Base.metadata.tables
    assert "application_team_member" not in Base.metadata.tables
    assert "meta_table_inherited_grant" not in Base.metadata.tables


def test_uncached_sdk_loader_validates_current_facts_and_fails_closed(monkeypatch):
    from mainsequence.client.models_user import User

    from metatables.api.app.auth.boundary import sdk_actor_facts
    user, team = uuid4(), uuid4()
    calls = []
    current = SimpleNamespace(uid=str(user), is_active=True, is_organization_admin=True, active_team_uids=[team])
    def lookup(cls, *args):
        calls.append(args)
        return current
    monkeypatch.setattr(User, 'get_by_uid', classmethod(lookup))
    monkeypatch.setattr(User, 'get_authenticated_user_details', classmethod(lookup))
    for local in (True, False):
        assert sdk_actor_facts(user, local=local) == (frozenset({team}), True)
    current.active_team_uids, current.is_organization_admin = [], False
    assert sdk_actor_facts(user, local=True) == (frozenset(), False)
    assert len(calls) == 3
    current.is_active = False
    with pytest.raises(HTTPException) as exc:
        sdk_actor_facts(user, local=False)
    assert exc.value.status_code == 503
