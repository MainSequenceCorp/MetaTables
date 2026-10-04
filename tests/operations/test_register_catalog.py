"""Catalog registration is permission-scoped and leaves physical storage untouched."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.runtime_data_sources import (
    ConnectionSettings,
    RuntimeDataSource,
)
from metatables.api.backend.operations.register_catalog import register_catalog_entry
from metatables.api.backend.persistence.models import (
    Base,
    MetaTable,
    MetaTableGrant,
    TimeIndexTable,
)


def _source(actor: TrustedActorFacts) -> RuntimeDataSource:
    uid = uuid4()
    return RuntimeDataSource(
        uid=uid,
        class_type="postgresql", status="AVAILABLE",
        storage_access_mode='read_write',
        connection=ConnectionSettings(
            host="127.0.0.1", port=5432, database_name="unused",
            database_user="unused", password=None, ssl_mode="disable",
            default_schema="public", default_charset=None, connection_timezone=None,
            tls_ca_certificate=None, tls_client_certificate=None, tls_client_key=None,
        ),
    )


def test_register_catalog_entry_grants_creator_and_is_idempotent(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    actor = TrustedActorFacts(
        user_uid=uuid4(), user_active=True, active_team_uids=frozenset(),
    )
    source = _source(actor)
    payload = {
        "data_source_uid": str(source.uid), "management_mode": "platform_managed",
        "physical_table_name": "observations", "identifier": "observations",
        "labels": ["Important"],
        "table_contract": {
            "physical": {},
            "columns": [{"name": "uid", "data_type": "uuid", "primary_key": True}],
            "indexes": [], "foreign_keys": [],
        },
    }
    with Session(engine) as session:
        session.commit()
        with pytest.raises(CatalogInvariantError, match="not authorized"):
            register_catalog_entry(
                session=session, actor=actor, source=source,
                payload=payload, time_indexed=False, allow_new=False,
            )
        session.rollback()
        first = register_catalog_entry(
            session=session, actor=actor, source=source,
            payload=payload, time_indexed=False, allow_new=True,
        )
        assert first.created is True
        assert first.table.provisioning_status == "reserved"
        assert first.table.physical_schema == "public"
        assert session.query(MetaTableGrant).count() == 1
        session.commit()
        second = register_catalog_entry(
            session=session, actor=actor, source=source,
            payload=payload, time_indexed=False, allow_new=False,
        )
        assert second.created is False
        assert second.table.uid == first.table.uid
        assert session.query(MetaTable).count() == 1
    engine.dispose()


def test_register_catalog_entry_creates_time_index_specialization(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    actor = TrustedActorFacts(
        user_uid=uuid4(), user_active=True, active_team_uids=frozenset(),
    )
    source = _source(actor)
    with Session(engine) as session:
        result = register_catalog_entry(
            session=session, actor=actor, source=source, time_indexed=True,
            allow_new=True, payload={
                "data_source_uid": str(source.uid),
                "physical_table_name": "events", "time_index_name": "observed_at",
                "cadence": "1d", "table_contract": {
                    "physical": {},
                    "columns": [
                        {"name": "observed_at", "data_type": "datetime"},
                        {"name": "value", "data_type": "float64"},
                    ],
                    "indexes": [], "foreign_keys": [],
                },
            },
        )
        assert result.table.kind == "time_index"
        specialized = session.get(TimeIndexTable, result.table.uid)
        assert specialized.time_index_name == "observed_at"
        assert specialized.index_names == ["observed_at"]
        assert specialized.cadence == "1d"
    engine.dispose()


def test_reregistration_updates_descriptions_without_erasing_them(tmp_path):
    from metatables.api.backend.operations.import_relations import keep_catalog_descriptions
    from metatables.api.backend.persistence.labels import LabelRepository
    from metatables.api.backend.persistence.models import MetaTableColumn, MetaTableSearchDocument

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    actor = TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset())
    source = _source(actor)

    def payload(description, labels, column_description):
        return {
            "data_source_uid": str(source.uid), "management_mode": "external_registered",
            "physical_table_name": "prices",
            "description": description, "labels": labels,
            "table_contract": {"physical": {"table_name": "prices"}, "columns": [
                {"name": "close", "data_type": "float64", "label": "Close", "description": column_description},
            ]},
        }

    def register(body, **options):
        return register_catalog_entry(session=session, actor=actor, source=source, payload=body,
                                      time_indexed=False, allow_new=True, **options)

    with Session(engine) as session:
        table = register(payload("Old.", ["old"], "Old close.")).table
        session.commit()
        assert register(payload("End-of-day equity prices.", ["equities"], "Closing price in USD.")).created is False
        session.commit()
        column = session.scalar(select(MetaTableColumn).where(MetaTableColumn.meta_table_uid == table.uid))
        assert table.description == "End-of-day equity prices."
        assert table.table_contract["columns"][0]["description"] == "Closing price in USD."
        assert column.description == "Closing price in USD." and column.label == "Close"
        assert [label.name for label in LabelRepository(session).list_for_target(
            kind="meta_table", target_uid=table.uid)] == ["equities"]
        assert "Closing price in USD." in session.get(MetaTableSearchDocument, table.uid).document

        register(payload(None, [], ""))
        register(payload("Ignored by imports.", ["ignored"], "Ignored."), update_metadata=False)
        session.commit()
        assert table.description == "End-of-day equity prices."
        assert column.description == "Closing price in USD."

        snapshot = {"comment": "Database comment.", "columns": []}
        value = {"columns": [{"name": "close", "description": "Column comment."},
                             {"name": "open", "description": "Open comment."}]}
        kept = keep_catalog_descriptions(table, value, snapshot)
        assert [item["description"] for item in kept["columns"]] == ["Closing price in USD.", "Open comment."]
        assert table.description == "End-of-day equity prices."
        table.description = None
        keep_catalog_descriptions(table, {"columns": []}, snapshot)
        assert table.description == "Database comment."
    engine.dispose()
