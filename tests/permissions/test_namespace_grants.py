"""Live namespace inheritance preserves independent direct access."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogInvariantError, TableRegistration
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.memberships import (
    add_membership,
    namespace_uids,
    remove_membership,
)
from metatables.api.backend.persistence.models import Base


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


def register(repo, name, *, namespace_uid=None):
    """Register a table in ``namespace_uid``, or in no namespace."""
    return repo.register_table(
        TableRegistration(
            data_source_uid=uuid4(),
            physical_table_name=name,
            namespace_uids=(namespace_uid,) if namespace_uid else (),
            management_mode="external_registered",
            schema_management_mode="external_registered",
            provisioning_status="active",
        )
    )


def actor(*, user_uid=None, team_uid=None):
    return TrustedActorFacts(
        user_uid=user_uid or uuid4(),
        user_active=True,
        active_team_uids=frozenset((team_uid,)) if team_uid else frozenset(),
    )


def test_namespace_grant_applies_existing_and_new_tables(catalog):
    catalog_repo = CatalogRepository(catalog)
    grant_repo = GrantRepository(catalog)
    namespace, _ = catalog_repo.get_or_create_namespace(
        name="market.data",
    )
    existing = register(catalog_repo, "existing")
    add_membership(catalog, table_uid=existing.uid, namespace_uid=namespace.uid, source="manual")
    team_uid = uuid4()
    namespace_grant, table_count = grant_repo.set_namespace_grant(
        namespace_uid=namespace.uid,
        principal_kind="team",
        principal_uid=team_uid,
        role="data_viewer",
    )
    assert table_count == 1
    second = register(
        catalog_repo,
        "second",
        namespace_uid=namespace.uid,
    )
    person = actor(team_uid=team_uid)
    assert grant_repo.may_access_table(table_uid=existing.uid, actor=person)
    assert grant_repo.may_access_table(table_uid=second.uid, actor=person)
    assert not grant_repo.may_access_table(table_uid=second.uid, actor=person, action="tables.update")
    same_grant, table_count = grant_repo.set_namespace_grant(
        namespace_uid=namespace.uid,
        principal_kind="team",
        principal_uid=team_uid,
        role="editor",
    )
    assert same_grant.uid == namespace_grant.uid
    assert table_count == 2
    assert grant_repo.may_access_table(table_uid=existing.uid, actor=person, action="tables.update")
    assert grant_repo.may_access_table(table_uid=second.uid, actor=person, action="tables.update")


def test_direct_grant_survives_namespace_revoke_unlink_and_deletion(catalog):
    catalog_repo = CatalogRepository(catalog)
    grant_repo = GrantRepository(catalog)
    namespace, _ = catalog_repo.get_or_create_namespace(
        name="market.data",
    )
    table = register(
        catalog_repo,
        "prices",
        namespace_uid=namespace.uid,
    )
    user_uid, team_uid = uuid4(), uuid4()
    person = actor(user_uid=user_uid, team_uid=team_uid)
    grant_repo.set_table_grant(
        table_uid=table.uid,
        principal_kind="user",
        principal_uid=user_uid,
        role="data_viewer",
    )
    grant_repo.set_namespace_grant(
        namespace_uid=namespace.uid,
        principal_kind="team",
        principal_uid=team_uid,
        role="editor",
    )
    assert grant_repo.may_access_table(table_uid=table.uid, actor=person, action="tables.update")
    assert grant_repo.revoke_namespace_grant(namespace_uid=namespace.uid, principal_kind="team", principal_uid=team_uid)
    assert not grant_repo.may_access_table(table_uid=table.uid, actor=person, action="tables.update")
    assert grant_repo.may_access_table(table_uid=table.uid, actor=person)
    grant_repo.set_namespace_grant(namespace_uid=namespace.uid, principal_kind="team", principal_uid=team_uid, role="editor")
    remove_membership(catalog, table_uid=table.uid, namespace_uid=namespace.uid)
    assert not grant_repo.may_access_table(table_uid=table.uid, actor=person, action="tables.update")
    assert grant_repo.may_access_table(table_uid=table.uid, actor=person)
    catalog_repo.delete_namespace(namespace_uid=namespace.uid)
    grant_repo.revoke_table_grant(table_uid=table.uid, principal_kind="user", principal_uid=user_uid)
    assert not grant_repo.may_access_table(table_uid=table.uid, actor=person)


def test_namespace_assignment_uses_catalog_resources(catalog):
    catalog_repo = CatalogRepository(catalog)
    grant_repo = GrantRepository(catalog)
    namespace, _ = catalog_repo.get_or_create_namespace(
        name="market.data",
    )
    foreign_table = register(catalog_repo, "foreign_table")
    add_membership(catalog, table_uid=foreign_table.uid, namespace_uid=namespace.uid, source="manual")
    assert namespace_uids(catalog, foreign_table.uid) == [namespace.uid]
    with pytest.raises(CatalogInvariantError):
        grant_repo.set_namespace_grant(namespace_uid=uuid4(), principal_kind="user", principal_uid=uuid4(), role="data_viewer")
