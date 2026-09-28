"""Catalog registration materializes and validates relational projections."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from api.backend.contracts.table_contracts import ContractValidationError
from api.backend.domain.catalog_rules import TableRegistration
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.models import (
    Base,
    MetaTable,
    MetaTableColumn,
    MetaTableForeignKey,
    MetaTableIndex,
)


@pytest.fixture
def session():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine) as current:
        yield current
    engine.dispose()


def _registration(*, organization_uid, environment_uid, data_source_uid, name, contract):
    return TableRegistration(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        data_source_uid=data_source_uid,
        physical_table_name=name,
        management_mode="external_registered",
        schema_management_mode="external_registered",
        provisioning_status="active",
        table_contract=contract,
    )


def _contract(name, *, foreign_keys=None, unique_uid=True):
    return {
        "physical": {"table_name": name},
        "columns": [
            {"name": "uid", "data_type": "uuid", "primary_key": unique_uid},
            {"name": "target_uid", "data_type": "uuid"},
        ],
        "indexes": [{"name": f"{name}_target_idx", "columns": ["target_uid"]}],
        "foreign_keys": foreign_keys or [],
    }


def test_registration_persists_normalized_contract_and_projections(session):
    organization_uid, environment_uid, data_source_uid = uuid4(), uuid4(), uuid4()
    repo = CatalogRepository(session)
    target = repo.register_table(
        _registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=data_source_uid,
            name="target",
            contract=_contract("target"),
        )
    )
    source = repo.register_table(
        _registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=data_source_uid,
            name="source",
            contract=_contract(
                "source",
                foreign_keys=[
                    {
                        "name": "source_target_fk",
                        "source_columns": ["target_uid"],
                        "target_meta_table_uid": str(target.uid),
                        "target_columns": ["uid"],
                        "on_delete": "SET_NULL",
                    }
                ],
            ),
        )
    )
    session.commit()
    assert source.table_contract["version"] == "relational-table.v1"
    assert [
        column.name
        for column in session.scalars(
            select(MetaTableColumn)
            .where(MetaTableColumn.meta_table_uid == source.uid)
            .order_by(MetaTableColumn.ordinal_position)
        )
    ] == ["uid", "target_uid"]
    index = session.scalar(
        select(MetaTableIndex).where(MetaTableIndex.meta_table_uid == source.uid)
    )
    assert index.name == "source_target_idx"
    foreign_key = session.scalar(
        select(MetaTableForeignKey).where(MetaTableForeignKey.source_table_uid == source.uid)
    )
    assert foreign_key.target_table_uid == target.uid
    assert foreign_key.on_delete == "set null"


@pytest.mark.parametrize(
    ("target_mode", "expected_code"),
    [
        ("other_data_source", "foreign_key_target_not_found"),
        ("not_unique", "foreign_key_target_columns_not_unique"),
        ("missing_column", "foreign_key_target_column_not_found"),
    ],
)
def test_invalid_target_rejected_before_source_registration(session, target_mode, expected_code):
    organization_uid, environment_uid, data_source_uid = uuid4(), uuid4(), uuid4()
    repo = CatalogRepository(session)
    target = repo.register_table(
        _registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=uuid4() if target_mode == "other_data_source" else data_source_uid,
            name="target",
            contract=_contract("target", unique_uid=target_mode != "not_unique"),
        )
    )
    before = session.query(MetaTable).count()
    with pytest.raises(ContractValidationError) as captured:
        repo.register_table(
            _registration(
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                data_source_uid=data_source_uid,
                name="source",
                contract=_contract(
                    "source",
                    foreign_keys=[
                        {
                            "source_columns": ["target_uid"],
                            "target_meta_table_uid": str(target.uid),
                            "target_columns": [
                                "unknown" if target_mode == "missing_column" else "uid"
                            ],
                        }
                    ],
                ),
            )
        )
    assert captured.value.code == expected_code
    assert session.query(MetaTable).count() == before
