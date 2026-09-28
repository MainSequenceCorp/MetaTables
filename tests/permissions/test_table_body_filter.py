"""The source body-filter aliases cannot reveal hidden rows through counts or pages."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError, TableRegistration
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.labels import LabelRepository
from api.backend.persistence.models import Base
from api.backend.persistence.table_body_filter import filter_visible_tables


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


def _table(catalog, *, organization_uid, environment_uid, data_source_uid, name, identifier):
    return CatalogRepository(catalog).register_table(TableRegistration(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        data_source_uid=data_source_uid,
        physical_table_name=name,
        identifier=identifier,
        management_mode="external_registered",
        schema_management_mode="external_registered",
        provisioning_status="active",
    ))


def test_body_filter_scopes_before_count_and_pagination(catalog):
    organization_uid, environment_uid, user_uid, source_uid = (uuid4() for _ in range(4))
    actor = TrustedActorFacts(user_uid, organization_uid, environment_uid, True, frozenset())
    namespace, _ = CatalogRepository(catalog).get_or_create_namespace(
        organization_uid=organization_uid, environment_uid=environment_uid, name=" Analytics "
    )
    visible = _table(catalog, organization_uid=organization_uid, environment_uid=environment_uid,
                     data_source_uid=source_uid, name="alpha_orders", identifier="alpha")
    hidden = _table(catalog, organization_uid=organization_uid, environment_uid=environment_uid,
                    data_source_uid=source_uid, name="alpha_private", identifier="private")
    other_environment = _table(catalog, organization_uid=organization_uid, environment_uid=uuid4(),
                               data_source_uid=source_uid, name="alpha_elsewhere", identifier="elsewhere")
    CatalogRepository(catalog).assign_namespace(table_uid=visible.uid, namespace_uid=namespace.uid)
    for table in (visible, other_environment):
        GrantRepository(catalog).set_table_grant(
            table_uid=table.uid, organization_uid=organization_uid,
            environment_uid=table.environment_uid, principal_kind="user", principal_uid=user_uid,
            can_view=True, can_edit=False,
        )
    LabelRepository(catalog).mutate_target(
        kind="meta_table", target_uid=visible.uid, organization_uid=organization_uid,
        mode="add", names=["Revenue"],
    )

    for filters in (
        {"q": "alpha"},
        {"data_source_uids": [str(source_uid)]},
        {"uids": [str(visible.uid), str(hidden.uid), str(other_environment.uid)]},
        {"namespace": "analytics"},
        {"namespace_uid__in": [str(namespace.uid)]},
        {"labels": "Revenue"},
        {"labels__contains": "VEN"},
        {"physical_table_name__contains": "orders"},
        {"organization_environment_uid__in": [str(environment_uid), str(other_environment.environment_uid)]},
    ):
        page = filter_visible_tables(catalog, actor=actor, filters=filters)
        assert page.count == 1, filters
        assert [row.uid for row in page.results] == [visible.uid], filters

    assert filter_visible_tables(catalog, actor=actor, filters={"uids": [str(hidden.uid)]}).count == 0
    assert filter_visible_tables(catalog, actor=actor, filters={"namespace__isnull": True}).count == 0
    assert filter_visible_tables(catalog, actor=actor, filters={"organization_environment__isnull": True}).count == 0
    assert filter_visible_tables(catalog, actor=actor, filters={"q": "alpha", "offset": 1}).results == ()
    assert filter_visible_tables(catalog, actor=actor, filters={"q": "alpha", "offset": 1}).count == 1


def test_body_filter_rejects_unknown_or_invalid_controls(catalog):
    actor = TrustedActorFacts(uuid4(), uuid4(), uuid4(), True, frozenset())
    for filters in (
        {}, {"limit": 1}, {"unexpected": "x", "q": "x"},
        {"uid__in": []}, {"uids": ["not-a-uid"]},
        {"q": "x", "limit": 5001}, {"q": "x", "offset": -1},
        {"q": "x", "ordering": ["hidden_field"]},
    ):
        with pytest.raises(CatalogInvariantError):
            filter_visible_tables(catalog, actor=actor, filters=filters)
