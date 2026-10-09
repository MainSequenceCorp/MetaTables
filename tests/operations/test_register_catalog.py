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


def _workload(*teams, admin=False):
    return TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(teams), is_admin=admin)


def _table_payload(source, namespace=None):
    payload = {
        "data_source_uid": str(source.uid), "management_mode": "platform_managed",
        "physical_table_name": "ledger__alembic_version", "identifier": "ledger.alembic_version",
        "table_contract": {"physical": {}, "columns": [
            {"name": "version_num", "data_type": "string", "primary_key": True}]},
    }
    return payload if namespace is None else {**payload, "namespace": namespace}


def test_team_owned_namespace_survives_workload_replacement(tmp_path):
    from metatables.api.backend.domain.catalog_rules import CatalogAccessError
    from metatables.api.backend.persistence.catalog import CatalogRepository
    from metatables.api.backend.persistence.grants import GrantRepository

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    team = uuid4()
    first, replacement, outsider = _workload(team), _workload(team), _workload()
    source = _source(first)

    def register(actor):
        return register_catalog_entry(session=session, actor=actor, source=source, time_indexed=False,
                                      allow_new=True, payload=_table_payload(source, "ledger"))

    with Session(engine) as session:
        namespace, _ = CatalogRepository(session).get_or_create_namespace(name="ledger")
        GrantRepository(session).set_namespace_grant(namespace_uid=namespace.uid, principal_kind="team",
                                                     principal_uid=team, can_edit=True)
        table = register(first).table
        session.commit()
        # The Team's namespace grant controls the table; its creator is only attributed.
        assert session.query(MetaTableGrant).count() == 0
        assert table.created_by_user_uid == first.user_uid
        assert register(replacement).created is False
        session.commit()
        with pytest.raises(CatalogAccessError) as refused:
            register(outsider)
        detail = refused.value.detail
        assert detail["code"] == "table_not_editable"
        assert detail["caller_user_uid"] == str(outsider.user_uid)
        assert detail["namespace"] == "ledger"
        assert "writers" not in detail
        assert f"Add {outsider.user_uid} to the Team with Writer on namespace 'ledger'" in detail["message"]
    engine.dispose()


def test_orphaned_owner_refusal_names_writers_only_to_readers(tmp_path):
    from metatables.api.backend.domain.catalog_rules import CatalogAccessError
    from metatables.api.backend.persistence.grants import GrantRepository

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    retired, reader, outsider = _workload(), _workload(), _workload()
    source = _source(retired)

    def register(actor):
        return register_catalog_entry(session=session, actor=actor, source=source, time_indexed=False,
                                      allow_new=True, payload=_table_payload(source))

    with Session(engine) as session:
        table = register(retired).table
        assert table.created_by_user_uid == retired.user_uid
        GrantRepository(session).set_table_grant(table_uid=table.uid, principal_kind="user",
                                                 principal_uid=reader.user_uid, can_edit=False)
        session.commit()
        with pytest.raises(CatalogAccessError) as refused:
            register(reader)
        assert refused.value.detail["writers"] == [
            {"principal_kind": "user", "principal_uid": str(retired.user_uid), "source": "direct"}]
        assert "Ask a Writer of the table" in refused.value.detail["message"]
        session.rollback()
        with pytest.raises(CatalogAccessError) as hidden:
            register(outsider)
        assert set(hidden.value.detail) == {"code", "message", "caller_user_uid"}
        assert "a Team with Writer on the table or its namespace" in hidden.value.detail["message"]
    engine.dispose()


def test_unwritable_namespace_refusal_explains_the_team_setup(tmp_path):
    from fastapi import HTTPException

    from metatables.api.app.routes.table_registration import _failure
    from metatables.api.backend.domain.catalog_rules import CatalogAccessError

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    workload = _workload(uuid4())
    source = _source(workload)
    with Session(engine) as session:
        with pytest.raises(CatalogAccessError) as refused:
            register_catalog_entry(session=session, actor=workload, source=source, time_indexed=False,
                                   allow_new=True, payload=_table_payload(source, "Ledger"))
        detail = refused.value.detail
        assert detail["code"] == "namespace_not_writable"
        assert detail["namespace"] == "ledger"
        assert "create the namespace and grant Writer to the Team" in detail["message"]
        with pytest.raises(HTTPException) as response:
            _failure(session, refused.value)
        assert response.value.status_code == 403 and response.value.detail == detail
        # An admin may still create the namespace in passing and keeps a creator grant,
        # so the table is never born without a Writer.
        admin = _workload(admin=True)
        table = register_catalog_entry(session=session, actor=admin, source=source, time_indexed=False,
                                       allow_new=True, payload=_table_payload(source, "ledger")).table
        assert [grant.principal_uid for grant in session.scalars(select(MetaTableGrant))] == [admin.user_uid]
        assert table.created_by_user_uid == admin.user_uid
    engine.dispose()
