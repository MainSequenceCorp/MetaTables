"""Catalog registration is permission-scoped and leaves physical storage untouched."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.data_source_rules import DataSourceCapabilities
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.runtime_data_sources import ConnectionSettings, RuntimeDataSource
from api.backend.operations.register_catalog import register_catalog_entry
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.models import Base, MetaTable, MetaTableGrant, TimeIndexTable


def _source(actor: TrustedActorFacts) -> RuntimeDataSource:
    uid = uuid4()
    return RuntimeDataSource(
        uid=uid, organization_uid=actor.organization_uid,
        environment_uid=actor.environment_uid, class_type="postgresql", status="AVAILABLE",
        capabilities=DataSourceCapabilities(
            uid=uid, organization_uid=actor.organization_uid,
            storage_access_mode="read_write", default_schema="public",
            enabled_capabilities=frozenset({"supports_table_registration"}),
        ),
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
        user_uid=uuid4(), organization_uid=uuid4(), environment_uid=uuid4(),
        user_active=True, active_team_uids=frozenset(),
    )
    source = _source(actor)
    payload = {
        "data_source_uid": str(source.uid), "management_mode": "platform_managed",
        "physical_table_name": "observations", "identifier": "observations",
        "namespace": "Research", "labels": ["Important"],
        "table_contract": {
            "physical": {},
            "columns": [{"name": "uid", "data_type": "uuid", "primary_key": True}],
            "indexes": [], "foreign_keys": [],
        },
    }
    with Session(engine) as session:
        ActorMembershipRepository(session).set_organization_member(
            organization_uid=actor.organization_uid, user_uid=actor.user_uid, active=True
        )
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
        user_uid=uuid4(), organization_uid=uuid4(), environment_uid=uuid4(),
        user_active=True, active_team_uids=frozenset(),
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
