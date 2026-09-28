"""Local UID-based labels replace Django content-type links."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from api.backend.domain.label_rules import LabelInvariantError, label_slug, normalize_label_name
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.labels import LabelRepository
from api.backend.persistence.models import Base, Label, MetaTable, MetaTableLabel, UpdateNodeLabel
from api.backend.persistence.updates import UpdateRepository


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


def register_table(session, organization_uid, *, time_index=False):
    return CatalogRepository(session).register_table(
        TableRegistration(
            organization_uid=organization_uid,
            environment_uid=uuid4(),
            data_source_uid=uuid4(),
            physical_table_name="labeled_table",
            management_mode="external_registered",
            schema_management_mode="external_registered",
            provisioning_status="active",
            time_index=TimeIndexSpec(
                time_index_name="observed_at",
                index_names=("observed_at",),
                columns_by_name={"observed_at": "timestamptz"},
            )
            if time_index
            else None,
        )
    )


def test_normalization_and_organization_label_identity(catalog):
    repo = LabelRepository(catalog)
    organization_uid = uuid4()
    assert normalize_label_name("  Café\t prices  ") == "Café prices"
    assert label_slug("Café prices") == "cafe-prices"
    first, created = repo.get_or_create(organization_uid=organization_uid, name="  Café\t prices  ")
    assert created
    same, created = repo.get_or_create(organization_uid=organization_uid, name="Cafe prices")
    assert not created and same.uid == first.uid
    other, created = repo.get_or_create(organization_uid=uuid4(), name="Cafe prices")
    assert created and other.uid != first.uid
    with pytest.raises(LabelInvariantError):
        repo.get_or_create(organization_uid=organization_uid, name="🙂")
    with pytest.raises(IntegrityError):
        with catalog.begin_nested():
            catalog.add(
                Label(
                    organization_uid=organization_uid,
                    name="Café prices",
                    slug="cafe-prices",
                )
            )
            catalog.flush()


def test_add_remove_replace_idempotent_and_cross_organization_rejected(catalog):
    organization_uid = uuid4()
    table = register_table(catalog, organization_uid)
    repo = LabelRepository(catalog)
    kwargs = {
        "kind": "meta_table",
        "target_uid": table.uid,
        "organization_uid": organization_uid,
    }
    labels = repo.mutate_target(**kwargs, mode="add", names=[" Equities ", "equities", ""])
    assert [label.name for label in labels] == ["Equities"]
    same_links = list(catalog.scalars(select(MetaTableLabel.uid)))
    assert [
        label.uid for label in repo.mutate_target(**kwargs, mode="add", names=["Equities"])
    ] == [labels[0].uid]
    assert list(catalog.scalars(select(MetaTableLabel.uid))) == same_links
    repo.mutate_target(**kwargs, mode="add", names=["Commodities"])
    assert [
        label.name
        for label in repo.mutate_target(**kwargs, mode="remove", label_uids=[labels[0].uid])
    ] == ["Commodities"]
    assert [
        label.name for label in repo.mutate_target(**kwargs, mode="replace", names=["Equities"])
    ] == ["Equities"]
    with pytest.raises(LabelInvariantError):
        repo.mutate_target(**{**kwargs, "organization_uid": uuid4()}, mode="add", names=["X"])
    with pytest.raises(LabelInvariantError):
        repo.mutate_target(**kwargs, mode="add", label_uids=[uuid4()])
    catalog.delete(catalog.get(MetaTable, table.uid))
    catalog.flush()
    assert catalog.scalar(select(MetaTableLabel.uid)) is None


def test_update_node_labels_use_local_update_uid(catalog):
    organization_uid = uuid4()
    table = register_table(catalog, organization_uid, time_index=True)
    update = UpdateRepository(catalog).register_update(
        output_table_uid=table.uid,
        update_hash="labeled_update",
        build_configuration={},
    )
    repo = LabelRepository(catalog)
    labels = repo.mutate_target(
        kind="update_node",
        target_uid=update.uid,
        organization_uid=organization_uid,
        mode="replace",
        names=["Freshness"],
    )
    assert [label.name for label in labels] == ["Freshness"]
    assert catalog.scalar(select(UpdateNodeLabel.update_uid)) == update.uid
    catalog.delete(update)
    catalog.flush()
    assert catalog.scalar(select(UpdateNodeLabel.uid)) is None
