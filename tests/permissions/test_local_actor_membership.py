"""Caller identity is admitted only against MetaTables-owned membership."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError, TableRegistration
from api.backend.persistence.actor_membership import (
    ActorMembershipRepository,
    MissingEnvironmentPolicy,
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
    org_uid, env_uid, user_uid, team_uid = (uuid4() for _ in range(4))
    members = ActorMembershipRepository(catalog)
    with pytest.raises(MissingEnvironmentPolicy):
        members.resolve_actor(environment_uid=env_uid, user_uid=user_uid)
    CatalogRepository(catalog).set_environment_protection(
        organization_uid=org_uid, environment_uid=env_uid, protected=False
    )
    assert members.resolve_actor(environment_uid=env_uid, user_uid=user_uid) is None
    members.set_organization_member(
        organization_uid=org_uid, user_uid=user_uid, active=True
    )
    members.set_team(organization_uid=org_uid, team_uid=team_uid, active=True)
    assert members.set_team_membership(
        organization_uid=org_uid, team_uid=team_uid, user_uid=user_uid, member=True
    )
    table = CatalogRepository(catalog).register_table(
        TableRegistration(
            organization_uid=org_uid,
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
        organization_uid=org_uid,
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
        organization_uid=org_uid, team_uid=team_uid, user_uid=user_uid, member=False
    )
    actor = members.resolve_actor(environment_uid=env_uid, user_uid=user_uid)
    assert actor is not None and not grants.may_access_table(table_uid=table.uid, actor=actor)
    members.set_team_membership(
        organization_uid=org_uid, team_uid=team_uid, user_uid=user_uid, member=True
    )
    members.set_team(organization_uid=org_uid, team_uid=team_uid, active=False)
    actor = members.resolve_actor(environment_uid=env_uid, user_uid=user_uid)
    assert actor is not None and not actor.active_team_uids
    members.set_organization_member(
        organization_uid=org_uid, user_uid=user_uid, active=False
    )
    assert members.resolve_actor(environment_uid=env_uid, user_uid=user_uid) is None


def test_team_identity_cannot_cross_organization(catalog):
    members = ActorMembershipRepository(catalog)
    org_uid, other_org_uid, user_uid, team_uid = (uuid4() for _ in range(4))
    members.set_organization_member(
        organization_uid=org_uid, user_uid=user_uid, active=True
    )
    members.set_team(organization_uid=other_org_uid, team_uid=team_uid, active=True)
    with pytest.raises(CatalogInvariantError, match="another Organization"):
        members.set_team(organization_uid=org_uid, team_uid=team_uid, active=True)
    with pytest.raises(CatalogInvariantError, match="this Organization"):
        members.set_team_membership(
            organization_uid=org_uid,
            team_uid=team_uid,
            user_uid=user_uid,
            member=True,
        )
