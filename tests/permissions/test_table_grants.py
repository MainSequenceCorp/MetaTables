"""Local grants never admit another Environment or an inactive actor."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError, TableRegistration
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, MetaTable, MetaTableGrant


@pytest.fixture
def catalog():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        organization_uid, environment_uid = uuid4(), uuid4()
        table = CatalogRepository(session).register_table(
            TableRegistration(
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                data_source_uid=uuid4(),
                physical_table_name="grant_test",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
            )
        )
        session.commit()
        yield session, table.uid, organization_uid, environment_uid
    engine.dispose()


def actor(organization_uid, environment_uid, *, user_uid=None, teams=(), active=True):
    return TrustedActorFacts(
        user_uid=user_uid or uuid4(),
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        user_active=active,
        active_team_uids=frozenset(teams),
    )


def test_direct_grant_default_deny_edit_and_revocation(catalog):
    session, table_uid, organization_uid, environment_uid = catalog
    repo = GrantRepository(session)
    person = actor(organization_uid, environment_uid)
    assert not repo.may_access_table(table_uid=table_uid, actor=person)
    grant = repo.set_table_grant(
        table_uid=table_uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="user",
        principal_uid=person.user_uid,
        can_view=True,
        can_edit=False,
    )
    assert repo.may_access_table(table_uid=table_uid, actor=person)
    assert not repo.may_access_table(table_uid=table_uid, actor=person, edit=True)
    updated = repo.set_table_grant(
        table_uid=table_uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="user",
        principal_uid=person.user_uid,
        can_view=True,
        can_edit=True,
    )
    assert updated.uid == grant.uid
    assert repo.may_access_table(table_uid=table_uid, actor=person, edit=True)
    assert repo.revoke_table_grant(
        table_uid=table_uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="user",
        principal_uid=person.user_uid,
    )
    assert not repo.may_access_table(table_uid=table_uid, actor=person)
    assert not repo.revoke_table_grant(
        table_uid=table_uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="user",
        principal_uid=person.user_uid,
    )


def test_team_grant_requires_current_membership_and_active_actor(catalog):
    session, table_uid, organization_uid, environment_uid = catalog
    repo = GrantRepository(session)
    team_uid = uuid4()
    repo.set_table_grant(
        table_uid=table_uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="team",
        principal_uid=team_uid,
        can_view=True,
        can_edit=True,
    )
    person = actor(organization_uid, environment_uid, teams=(team_uid,))
    assert repo.may_access_table(table_uid=table_uid, actor=person, edit=True)
    assert not repo.may_access_table(
        table_uid=table_uid,
        actor=actor(organization_uid, environment_uid, user_uid=person.user_uid),
    )
    assert not repo.may_access_table(
        table_uid=table_uid,
        actor=actor(
            organization_uid,
            environment_uid,
            user_uid=person.user_uid,
            teams=(team_uid,),
            active=False,
        ),
    )
    assert not repo.may_access_table(
        table_uid=table_uid,
        actor=actor(uuid4(), environment_uid, teams=(team_uid,)),
    )
    assert not repo.may_access_table(
        table_uid=table_uid,
        actor=actor(organization_uid, uuid4(), teams=(team_uid,)),
    )


def test_cross_scope_mutation_and_invalid_grants_rejected(catalog):
    session, table_uid, organization_uid, environment_uid = catalog
    repo = GrantRepository(session)
    for scope in (
        {"organization_uid": uuid4(), "environment_uid": environment_uid},
        {"organization_uid": organization_uid, "environment_uid": uuid4()},
    ):
        with pytest.raises(CatalogInvariantError):
            repo.set_table_grant(
                table_uid=table_uid,
                principal_kind="user",
                principal_uid=uuid4(),
                can_view=True,
                can_edit=False,
                **scope,
            )
    with pytest.raises(CatalogInvariantError, match="edit grant"):
        repo.set_table_grant(
            table_uid=table_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            principal_kind="user",
            principal_uid=uuid4(),
            can_view=False,
            can_edit=True,
        )
    with pytest.raises(CatalogInvariantError, match="principal_kind"):
        repo.set_table_grant(
            table_uid=table_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            principal_kind="organization",
            principal_uid=uuid4(),
            can_view=True,
            can_edit=False,
        )
    assert session.scalar(select(MetaTableGrant.uid)) is None


def test_database_constraints_and_cascade(catalog):
    session, table_uid, organization_uid, environment_uid = catalog
    repo = GrantRepository(session)
    team_uid = uuid4()
    repo.set_table_grant(
        table_uid=table_uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="team",
        principal_uid=team_uid,
        can_view=True,
        can_edit=False,
    )
    session.commit()
    with pytest.raises(IntegrityError):
        with session.begin_nested():
            session.add(
                MetaTableGrant(
                    meta_table_uid=table_uid,
                    principal_kind="team",
                    principal_uid=team_uid,
                    can_view=True,
                    can_edit=False,
                )
            )
            session.flush()
    with pytest.raises(IntegrityError):
        with session.begin_nested():
            session.add(
                MetaTableGrant(
                    meta_table_uid=table_uid,
                    principal_kind="team",
                    principal_uid=uuid4(),
                    can_view=False,
                    can_edit=True,
                )
            )
            session.flush()
    session.delete(session.get(MetaTable, table_uid))
    session.commit()
    assert session.scalar(select(MetaTableGrant.uid)) is None


def test_collection_count_and_page_filter_before_pagination(catalog):
    session, visible_uid, organization_uid, environment_uid = catalog
    repo = GrantRepository(session)
    person = actor(organization_uid, environment_uid)
    other_uid = (
        CatalogRepository(session)
        .register_table(
            TableRegistration(
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                data_source_uid=uuid4(),
                physical_table_name="other_table",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
            )
        )
        .uid
    )
    repo.set_table_grant(
        table_uid=visible_uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        principal_kind="user",
        principal_uid=person.user_uid,
        can_view=True,
        can_edit=False,
    )
    predicate = repo.table_access_predicate(person)
    assert session.scalar(select(func.count()).select_from(MetaTable).where(predicate)) == 1
    page = session.scalars(
        select(MetaTable)
        .where(predicate)
        .order_by(MetaTable.physical_table_name)
        .limit(1)
        .offset(0)
    ).all()
    assert [table.uid for table in page] == [visible_uid]
    assert other_uid not in [table.uid for table in page]
    inactive = actor(organization_uid, environment_uid, user_uid=person.user_uid, active=False)
    assert (
        session.scalar(
            select(func.count()).select_from(MetaTable).where(repo.table_access_predicate(inactive))
        )
        == 0
    )
