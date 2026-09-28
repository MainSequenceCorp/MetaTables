"""Namespace propagation copies grants without erasing table-specific access."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError, TableRegistration
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, MetaTableInheritedGrant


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


def register(repo, organization_uid, environment_uid, name, *, namespace_uid=None):
    return repo.register_table(
        TableRegistration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=uuid4(),
            physical_table_name=name,
            namespace_uid=namespace_uid,
            management_mode="external_registered",
            schema_management_mode="external_registered",
            provisioning_status="active",
        )
    )


def actor(organization_uid, environment_uid, *, user_uid=None, team_uid=None):
    return TrustedActorFacts(
        user_uid=user_uid or uuid4(),
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        user_active=True,
        active_team_uids=frozenset((team_uid,)) if team_uid else frozenset(),
    )


def test_namespace_grant_applies_existing_and_new_tables(catalog):
    organization_uid, environment_uid = uuid4(), uuid4()
    catalog_repo = CatalogRepository(catalog)
    grant_repo = GrantRepository(catalog)
    namespace, _ = catalog_repo.get_or_create_namespace(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        name="market.data",
    )
    existing = register(catalog_repo, organization_uid, environment_uid, "existing")
    catalog_repo.assign_namespace(table_uid=existing.uid, namespace_uid=namespace.uid)
    team_uid = uuid4()
    namespace_grant, table_count = grant_repo.set_namespace_grant(
        namespace_uid=namespace.uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="team",
        principal_uid=team_uid,
        can_view=True,
        can_edit=False,
    )
    assert table_count == 1
    second = register(
        catalog_repo,
        organization_uid,
        environment_uid,
        "second",
        namespace_uid=namespace.uid,
    )
    person = actor(organization_uid, environment_uid, team_uid=team_uid)
    assert grant_repo.may_access_table(table_uid=existing.uid, actor=person)
    assert grant_repo.may_access_table(table_uid=second.uid, actor=person)
    assert not grant_repo.may_access_table(table_uid=second.uid, actor=person, edit=True)
    same_grant, table_count = grant_repo.set_namespace_grant(
        namespace_uid=namespace.uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="team",
        principal_uid=team_uid,
        can_view=True,
        can_edit=True,
    )
    assert same_grant.uid == namespace_grant.uid
    assert table_count == 2
    assert grant_repo.may_access_table(table_uid=existing.uid, actor=person, edit=True)
    assert grant_repo.may_access_table(table_uid=second.uid, actor=person, edit=True)
    assert grant_repo.propagate_namespace_grants(
        namespace_uid=namespace.uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
    ) == (2, 2)
    assert len(list(catalog.scalars(select(MetaTableInheritedGrant)))) == 2


def test_direct_grant_survives_namespace_revoke_unlink_and_deletion(catalog):
    organization_uid, environment_uid = uuid4(), uuid4()
    catalog_repo = CatalogRepository(catalog)
    grant_repo = GrantRepository(catalog)
    namespace, _ = catalog_repo.get_or_create_namespace(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        name="market.data",
    )
    table = register(
        catalog_repo,
        organization_uid,
        environment_uid,
        "prices",
        namespace_uid=namespace.uid,
    )
    user_uid, team_uid = uuid4(), uuid4()
    person = actor(organization_uid, environment_uid, user_uid=user_uid, team_uid=team_uid)
    grant_repo.set_table_grant(
        table_uid=table.uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="user",
        principal_uid=user_uid,
        can_view=True,
        can_edit=False,
    )
    grant_repo.set_namespace_grant(
        namespace_uid=namespace.uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="team",
        principal_uid=team_uid,
        can_view=True,
        can_edit=True,
    )
    assert grant_repo.may_access_table(table_uid=table.uid, actor=person, edit=True)
    assert grant_repo.revoke_namespace_grant(
        namespace_uid=namespace.uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="team",
        principal_uid=team_uid,
    )
    catalog_repo.assign_namespace(table_uid=table.uid, namespace_uid=None)
    assert grant_repo.may_access_table(table_uid=table.uid, actor=person, edit=True)
    assert (
        catalog_repo.delete_namespace(
            namespace_uid=namespace.uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
        )
        == 0
    )
    assert grant_repo.may_access_table(table_uid=table.uid, actor=person, edit=True)
    assert grant_repo.revoke_table_grant(
        table_uid=table.uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="user",
        principal_uid=user_uid,
    )
    assert grant_repo.may_access_table(table_uid=table.uid, actor=person, edit=True)
    assert not grant_repo.may_access_table(
        table_uid=table.uid,
        actor=actor(organization_uid, environment_uid, user_uid=user_uid),
    )


def test_cross_environment_namespace_assignment_and_propagation_rejected(catalog):
    organization_uid, environment_uid, other_environment_uid = uuid4(), uuid4(), uuid4()
    catalog_repo = CatalogRepository(catalog)
    grant_repo = GrantRepository(catalog)
    namespace, _ = catalog_repo.get_or_create_namespace(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        name="market.data",
    )
    foreign_table = register(catalog_repo, organization_uid, other_environment_uid, "foreign_table")
    with pytest.raises(CatalogInvariantError):
        catalog_repo.assign_namespace(table_uid=foreign_table.uid, namespace_uid=namespace.uid)
    with pytest.raises(CatalogInvariantError):
        grant_repo.apply_namespace_grants_to_table(
            table_uid=foreign_table.uid,
            namespace_uid=namespace.uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
        )
    with pytest.raises(CatalogInvariantError):
        grant_repo.propagate_namespace_grants(
            namespace_uid=namespace.uid,
            organization_uid=organization_uid,
            environment_uid=other_environment_uid,
        )
