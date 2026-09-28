"""Authenticated callers need only application-owned team grants."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError, TableRegistration
from api.backend.persistence.actor_membership import (
    ActorMembershipRepository,
)
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base


@pytest.fixture
def catalog():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_local_member_team_revocation_and_environment_scope(catalog):
    env_uid, user_uid, team_uid = (uuid4() for _ in range(3))
    members = ActorMembershipRepository(catalog)
    assert members.resolve_actor(environment_uid=env_uid, user_uid=user_uid).user_active
    CatalogRepository(catalog).set_environment_protection(
         environment_uid=env_uid, protected=False
    )
    assert members.resolve_actor(environment_uid=env_uid, user_uid=user_uid).user_active
    members.set_team(team_uid=team_uid, active=True)
    assert members.set_team_membership(
         team_uid=team_uid, user_uid=user_uid, member=True
    )
    table = CatalogRepository(catalog).register_table(
        TableRegistration(
            environment_uid=env_uid,
            data_source_uid=uuid4(),
            physical_table_name="team_table",
            management_mode="external_registered",
            schema_management_mode="external_registered",
            provisioning_status="active",
        )
    )
    grants = GrantRepository(catalog)
    grants.set_table_grant(
        table_uid=table.uid,
        environment_uid=env_uid,
        principal_kind="team",
        principal_uid=team_uid,
        can_view=True,
        can_edit=False,
    )
    actor = members.resolve_actor(environment_uid=env_uid, user_uid=user_uid)
    assert actor is not None and actor.active_team_uids == frozenset({team_uid})
    assert grants.may_access_table(table_uid=table.uid, actor=actor)
    assert members.set_team_membership(
         team_uid=team_uid, user_uid=user_uid, member=False
    )
    actor = members.resolve_actor(environment_uid=env_uid, user_uid=user_uid)
    assert actor is not None and not grants.may_access_table(table_uid=table.uid, actor=actor)
    members.set_team_membership(
         team_uid=team_uid, user_uid=user_uid, member=True
    )
    members.set_team(team_uid=team_uid, active=False)
    actor = members.resolve_actor(environment_uid=env_uid, user_uid=user_uid)
    assert actor is not None and not actor.active_team_uids
    assert members.resolve_actor(environment_uid=env_uid, user_uid=user_uid).user_active


def test_unknown_team_cannot_receive_members(catalog):
    members = ActorMembershipRepository(catalog)
    with pytest.raises(CatalogInvariantError, match="Team"):
        members.set_team_membership(team_uid=uuid4(), user_uid=uuid4(), member=True)
