"""Visible catalog queries filter before search, counts, and pagination."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError, TableRegistration
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base
from api.backend.persistence.table_queries import TableQueryRepository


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


def test_visibility_precedes_search_count_and_page(catalog):
    organization_uid, environment_uid = uuid4(), uuid4()
    actor = TrustedActorFacts(
        user_uid=uuid4(),
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        user_active=True,
        active_team_uids=frozenset(),
    )
    catalog_repo = CatalogRepository(catalog)
    grant_repo = GrantRepository(catalog)
    visible = []
    for name, allowed in (
        ("alpha_1", True),
        ("alpha_2", False),
        ("alpha_3", True),
        ("percent_table", True),
    ):
        table = catalog_repo.register_table(
            TableRegistration(
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                data_source_uid=uuid4(),
                physical_table_name=name,
                identifier="Percent%Table" if name == "percent_table" else None,
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
            )
        )
        if allowed:
            visible.append(table.uid)
            grant_repo.set_table_grant(
                table_uid=table.uid,
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                principal_kind="user",
                principal_uid=actor.user_uid,
                can_view=True,
                can_edit=False,
            )
        else:
            hidden_uid = table.uid
    query = TableQueryRepository(catalog)
    page = query.list_visible(actor=actor, search="alpha", limit=1)
    assert page.count == 2
    assert [table.physical_table_name for table in page.results] == ["alpha_1"]
    next_page = query.list_visible(actor=actor, search="alpha", limit=1, offset=1)
    assert next_page.count == 2
    assert [table.physical_table_name for table in next_page.results] == ["alpha_3"]
    assert query.get_visible(table_uid=hidden_uid, actor=actor) is None
    assert query.get_visible(table_uid=visible[0], actor=actor) is not None
    assert query.get_visible(table_uid=visible[0], actor=actor, edit=True) is None
    assert query.list_visible(actor=actor, search=str(hidden_uid)).count == 0
    assert query.list_visible(actor=actor, search=str(visible[0])).count == 1
    assert query.list_visible(actor=actor, search="%").count == 1
    assert query.list_visible(actor=actor, search="_").count == 3


def test_invalid_pagination_and_inactive_actor(catalog):
    actor = TrustedActorFacts(
        user_uid=uuid4(),
        organization_uid=uuid4(),
        environment_uid=uuid4(),
        user_active=False,
        active_team_uids=frozenset(),
    )
    query = TableQueryRepository(catalog)
    assert query.list_visible(actor=actor).count == 0
    for options in ({"limit": 0}, {"limit": 501}, {"offset": -1}, {"kind": "other"}):
        with pytest.raises(CatalogInvariantError):
            query.list_visible(actor=actor, **options)
