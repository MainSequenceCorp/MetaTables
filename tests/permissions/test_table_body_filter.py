"""The source body-filter aliases cannot reveal hidden rows through counts or pages."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogInvariantError, TableRegistration
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.labels import LabelRepository
from metatables.api.backend.persistence.models import Base, DataSource
from metatables.api.backend.persistence.table_body_filter import filter_visible_tables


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


def _table(catalog, *, data_source_uid, name, identifier):
    return CatalogRepository(catalog).register_table(TableRegistration(
        data_source_uid=data_source_uid,
        physical_table_name=name,
        identifier=identifier,
        management_mode="external_registered",
        schema_management_mode="external_registered",
        provisioning_status="active",
    ))


def test_body_filter_scopes_before_count_and_pagination(catalog):
    environment_uid, user_uid, source_uid = (uuid4() for _ in range(3))
    actor = TrustedActorFacts(user_uid, True, frozenset())
    namespace, _ = CatalogRepository(catalog).get_or_create_namespace(data_source_uid=source_uid, name="analytics")
    visible = _table(catalog, data_source_uid=source_uid, name="alpha_orders", identifier="alpha")
    hidden = _table(catalog, data_source_uid=source_uid, name="alpha_private", identifier="private")
    other_environment = _table(catalog, data_source_uid=source_uid, name="alpha_elsewhere", identifier="elsewhere")
    visible.namespace_uid = namespace.uid
    catalog.flush()
    for table in (visible,):
        GrantRepository(catalog).set_table_grant(
            table_uid=table.uid,
            principal_kind="user", principal_uid=user_uid, role="data_viewer",
        )
    LabelRepository(catalog).mutate_target(
        kind="meta_table", target_uid=visible.uid,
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
    ):
        page = filter_visible_tables(catalog, actor=actor, filters=filters)
        assert page.count == 1, filters
        assert [row.uid for row in page.results] == [visible.uid], filters

    assert filter_visible_tables(catalog, actor=actor, filters={"uids": [str(hidden.uid)]}).count == 0
    assert filter_visible_tables(catalog, actor=actor, filters={"namespace__isnull": True}).count == 0
    with pytest.raises(CatalogInvariantError, match="Unknown body filters"):
        filter_visible_tables(catalog, actor=actor, filters={"environment__isnull": True})
    assert filter_visible_tables(catalog, actor=actor, filters={"q": "alpha", "offset": 1}).results == ()
    assert filter_visible_tables(catalog, actor=actor, filters={"q": "alpha", "offset": 1}).count == 1


def test_sqlite_finds_a_table_by_its_own_name_and_by_the_stored_one(catalog):
    """A lookup that works when hosted also works locally (ADR 0042)."""
    actor = TrustedActorFacts(uuid4(), True, frozenset(), is_admin=True)
    local = DataSource(created_by_user_uid=actor.user_uid, display_name="local", class_type="sqlite", status="AVAILABLE", configuration={})
    hosted = DataSource(created_by_user_uid=actor.user_uid, display_name="hosted", class_type="postgresql", status="AVAILABLE", configuration={})
    catalog.add_all([local, hosted])
    catalog.flush()
    for source, namespace, name in ((local, "ledger", "ledger__account"), (local, "sales", "sales__account"),
                                    (local, None, "account"), (hosted, "other", "other__account")):
        table = _table(catalog, data_source_uid=source.uid, name=name, identifier=name)
        if namespace:
            table.namespace_uid = CatalogRepository(catalog).get_or_create_namespace(
                data_source_uid=source.uid, name=namespace)[0].uid
    catalog.flush()

    def names(**filters):
        return {row.physical_table_name for row in filter_visible_tables(catalog, actor=actor, filters=filters).results}

    assert names(physical_table_name="account", namespace="ledger") == {"ledger__account"}
    assert names(physical_table_name__in=["account"], namespace="sales") == {"sales__account"}
    assert names(physical_table_name="ledger__account") == {"ledger__account"}
    assert names(physical_table_name="account") == {"account", "ledger__account", "sales__account"}
    assert names(physical_table_name="account", namespace="other") == set()  # its name really has the prefix


def test_body_filter_rejects_unknown_or_invalid_controls(catalog):
    actor = TrustedActorFacts(uuid4(), True, frozenset())
    for filters in (
        {"environment_uid": str(uuid4())}, {"unexpected": "x", "q": "x"},
        {"uid__in": []}, {"uids": ["not-a-uid"]},
        {"q": "x", "limit": 5001}, {"q": "x", "offset": -1},
        {"q": "x", "ordering": ["hidden_field"]},
    ):
        with pytest.raises(CatalogInvariantError):
            filter_visible_tables(catalog, actor=actor, filters=filters)
