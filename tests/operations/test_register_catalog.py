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
from metatables.api.backend.persistence.memberships import namespace_uids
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


def _workload(*teams, admin=False, workload=False):
    return TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(teams), is_admin=admin,
                             check_workload=(lambda: workload))


def _table_payload(source, namespace=None, name="ledger__alembic_version"):
    payload = {
        "data_source_uid": str(source.uid), "management_mode": "platform_managed",
        "physical_table_name": name, "identifier": name.replace("__", "."),
        "table_contract": {"physical": {}, "columns": [
            {"name": "version_num", "data_type": "string", "primary_key": True}]},
    }
    return payload if namespace is None else {**payload, "namespaces": [namespace]}


def test_a_team_owned_namespace_gives_its_workload_members_nothing(tmp_path):
    """Teams are for people and branches for workloads (#182): a workload User in the
    namespace's editor Team is refused like an outsider, and a person in it is not."""
    from metatables.api.backend.domain.catalog_rules import CatalogAccessError
    from metatables.api.backend.persistence.catalog import CatalogRepository
    from metatables.api.backend.persistence.grants import GrantRepository

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    team = uuid4()
    person, member, replacement = _workload(team), _workload(team, workload=True), _workload(team, workload=True)
    source = _source(person)

    def register(actor):
        return register_catalog_entry(session=session, actor=actor, source=source, time_indexed=False,
                                      allow_new=True, payload=_table_payload(source, "ledger"))

    with Session(engine) as session:
        namespace, _ = CatalogRepository(session).get_or_create_namespace(name="ledger")
        GrantRepository(session).set_namespace_grant(namespace_uid=namespace.uid, principal_kind="team",
                                                     principal_uid=team, role="editor")
        table = register(person).table
        session.commit()
        # The namespace's roles cover the table; its creator is only attributed.
        assert session.query(MetaTableGrant).count() == 0
        assert table.created_by_user_uid == person.user_uid
        for workload in (member, replacement):
            with pytest.raises(CatalogAccessError) as refused:
                register(workload)
            detail = refused.value.detail
            assert detail["code"] == "table_not_editable" and detail["action"] == "tables.update"
            assert detail["caller_user_uid"] == str(workload.user_uid)
            assert detail["namespaces"] == ["ledger"]
            assert "owners" not in detail
            assert f"Ask an owner of namespace 'ledger' to grant {workload.user_uid} editor" in detail["message"]
            assert "through a Team" not in detail["message"]
    engine.dispose()


def test_a_refused_workload_is_told_to_have_its_branch_granted(tmp_path):
    """Teams are for people and branches for workloads (#182): the refusal names the branch."""
    from metatables.api.backend.domain.catalog_rules import CatalogAccessError
    from metatables.api.backend.domain.permission_rules import editor_grantee
    from metatables.api.backend.persistence.catalog import CatalogRepository

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    branch = uuid4()
    owner = _workload(admin=True)
    on_a_branch = TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(),
                                    check_workload=lambda: True, check_branch=lambda _always: branch)
    source = _source(owner)

    def register(actor):
        return register_catalog_entry(session=session, actor=actor, source=source, time_indexed=False,
                                      allow_new=True, payload=_table_payload(source, "ledger"))

    with Session(engine) as session:
        CatalogRepository(session).get_or_create_namespace(name="ledger")
        with pytest.raises(CatalogAccessError) as refused:
            register(on_a_branch)
        detail = refused.value.detail
        assert detail["code"] == "namespace_access_required"
        assert detail["caller_user_uid"] == str(on_a_branch.user_uid)
        assert detail["caller_branch_uid"] == str(branch)
        assert f"to grant branch {branch} editor on it (principal kind 'branch')" in detail["message"]
        assert "through a Team" not in detail["message"]
        register(owner)
        session.commit()
        with pytest.raises(CatalogAccessError) as refused:
            register(on_a_branch)
        detail = refused.value.detail
        assert detail["code"] == "table_not_editable" and detail["caller_branch_uid"] == str(branch)
        assert f"Ask an owner of namespace 'ledger' to grant branch {branch} editor on it" in detail["message"]
    engine.dispose()

    person = _workload()
    assert editor_grantee(person) == (str(person.user_uid), ", directly or through a Team", None)
    # A workload with no branch, and one whose branch cannot be read, are named themselves.
    no_branch = _workload(workload=True)
    assert editor_grantee(no_branch) == (str(no_branch.user_uid), "", None)

    def unreadable(_always):
        raise RuntimeError("platform unavailable")

    failing = TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(),
                                check_workload=lambda: True, check_branch=unreadable)
    assert editor_grantee(failing) == (str(failing.user_uid), "", None)


def test_a_refusal_asks_for_current_team_membership_before_it_stands(tmp_path):
    """A day-old "not a member" answer never refuses registration (#80)."""
    from dataclasses import replace

    from metatables.api.backend.domain.catalog_rules import CatalogAccessError
    from metatables.api.backend.persistence.catalog import CatalogRepository
    from metatables.api.backend.persistence.grants import GrantRepository

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    team = uuid4()
    person = _workload()
    source = _source(person)
    asked = []

    def answering(cached, current):
        """The person as admitted with ``cached`` teams; the platform now says ``current``."""
        def check(max_age):
            asked.append(max_age)
            return frozenset(current)
        return replace(person, active_team_uids=frozenset(cached), check_teams=check)

    def register(actor, name="ledger__alembic_version"):
        return register_catalog_entry(session=session, actor=actor, source=source, time_indexed=False,
                                      allow_new=True, payload=_table_payload(source, "ledger", name))

    with Session(engine) as session:
        namespace, _ = CatalogRepository(session).get_or_create_namespace(name="ledger")
        GrantRepository(session).set_namespace_grant(namespace_uid=namespace.uid, principal_kind="team",
                                                     principal_uid=team, role="editor")
        session.commit()
        # Still not a member: refused after one fresh question.
        with pytest.raises(CatalogAccessError) as refused:
            register(answering((), ()))
        assert refused.value.detail["code"] == "namespace_access_required" and asked == [0]
        session.rollback()
        # Added to the Team since the cached answer: accepted on the next run.
        asked.clear()
        assert register(answering((), (team,))).created is True and asked == [0]
        session.commit()
        # Re-registering the existing table rechecks tables.update the same way.
        asked.clear()
        assert register(answering((), (team,))).created is False and asked == [0]
        # A request the cached answer accepts never asks again.
        asked.clear()
        assert register(answering((team,), ()), "ledger__entries").created is True and asked == []
    engine.dispose()


def test_table_refusal_names_owners_only_to_callers_who_see_the_table(tmp_path):
    from metatables.api.backend.domain.catalog_rules import CatalogAccessError
    from metatables.api.backend.persistence.grants import GrantRepository

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    creator, viewer, outsider = _workload(), _workload(), _workload()
    source = _source(creator)

    def register(actor):
        return register_catalog_entry(session=session, actor=actor, source=source, time_indexed=False,
                                      allow_new=True, payload=_table_payload(source))

    with Session(engine) as session:
        table = register(creator).table
        # A person who creates a table outside any namespace owns it.
        assert [(g.principal_uid, g.access_level) for g in session.scalars(select(MetaTableGrant))] == [
            (creator.user_uid, "owner")]
        GrantRepository(session).set_table_grant(table_uid=table.uid, principal_kind="user",
                                                 principal_uid=viewer.user_uid, role="data_viewer")
        session.commit()
        with pytest.raises(CatalogAccessError) as refused:
            register(viewer)
        assert refused.value.detail["owners"] == [
            {"principal_kind": "user", "principal_uid": str(creator.user_uid), "source": "direct"}]
        assert "Ask an owner of the table" in refused.value.detail["message"]
        session.rollback()
        with pytest.raises(CatalogAccessError) as hidden:
            register(outsider)
        assert set(hidden.value.detail) == {"code", "message", "caller_user_uid", "action"}
    engine.dispose()


def test_registration_creates_a_missing_namespace(tmp_path):
    """A workload creates the namespace and gets editor; the people who manage it manage access. A person owns it."""
    from metatables.api.backend.domain.catalog_rules import CatalogAccessError
    from metatables.api.backend.persistence.models import Namespace, NamespaceGrant

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    job, second_job, person, admin = (_workload(workload=True), _workload(workload=True), _workload(),
                                      _workload(admin=True))
    source = _source(job)

    def register(actor, namespace, name="ledger__alembic_version"):
        return register_catalog_entry(session=session, actor=actor, source=source, time_indexed=False,
                                      allow_new=True, payload=_table_payload(source, namespace, name))

    def bindings(name):
        namespace = session.scalar(select(Namespace).where(Namespace.name == name))
        return namespace, {(g.principal_uid, g.access_level) for g in session.scalars(
            select(NamespaceGrant).where(NamespaceGrant.namespace_uid == namespace.uid))}

    with Session(engine) as session:
        table = register(job, "Ledger").table
        namespace, granted = bindings("ledger")
        assert granted == {(job.user_uid, "editor")}  # Never owner.
        assert namespace.created_by_workload_uid == job.user_uid
        assert namespace_uids(session, table.uid) == [namespace.uid]
        assert session.query(MetaTableGrant).count() == 0  # The namespace's roles cover its tables.
        session.commit()
        # The Job's next run, and its next table, need nothing more.
        assert register(job, "ledger").created is False
        assert register(job, "ledger", "ledger__entries").created is True
        session.commit()
        # Once the namespace exists, any other caller needs tables.create on it.
        with pytest.raises(CatalogAccessError) as refused:
            register(second_job, "ledger", "ledger__second")
        detail = refused.value.detail
        assert detail["code"] == "namespace_access_required" and detail["action"] == "tables.create"
        assert detail["owners"] == []  # The second Job cannot see the namespace.
        assert "a manager of the workload that created it" in detail["message"]
        session.rollback()
        for actor, name in ((person, "crm"), (admin, "fresh")):
            table = register(actor, name, f"{name}__accounts").table
            namespace, granted = bindings(name)
            assert granted == {(actor.user_uid, "owner")} and namespace.created_by_workload_uid is None
            assert table.created_by_user_uid == actor.user_uid
    engine.dispose()


def test_namespace_refusals_name_the_missing_step(tmp_path):
    from fastapi import HTTPException

    from metatables.api.app.routes.table_registration import _failure
    from metatables.api.backend.domain.catalog_rules import CatalogAccessError
    from metatables.api.backend.persistence.catalog import CatalogRepository
    from metatables.api.backend.persistence.grants import GrantRepository

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    job, owner = _workload(workload=True), _workload()
    source = _source(job)

    def register(actor, namespace):
        return register_catalog_entry(session=session, actor=actor, source=source, time_indexed=False,
                                      allow_new=True, payload=_table_payload(source, namespace))

    with Session(engine) as session:
        namespace, _ = CatalogRepository(session).get_or_create_namespace(name="ledger")
        GrantRepository(session).set_namespace_grant(namespace_uid=namespace.uid, principal_kind="user",
                                                     principal_uid=owner.user_uid, role="owner")
        GrantRepository(session).set_namespace_grant(namespace_uid=namespace.uid, principal_kind="user",
                                                     principal_uid=job.user_uid, role="data_writer")
        session.commit()
        with pytest.raises(CatalogAccessError) as no_create:
            register(job, "ledger")
        detail = no_create.value.detail
        assert detail["code"] == "namespace_access_required" and detail["namespace"] == "ledger"
        assert detail["action"] == "tables.create"
        assert detail["owners"] == [{"principal_kind": "user", "principal_uid": str(owner.user_uid)}]
        with pytest.raises(HTTPException) as response:
            _failure(session, no_create.value)
        assert response.value.status_code == 403 and response.value.detail == detail
        session.rollback()
        # A workload never creates tables outside a namespace; a person does and owns them.
        with pytest.raises(CatalogAccessError) as outside:
            register(job, None)
        assert outside.value.detail["code"] == "namespace_required"
    engine.dispose()


def test_reregistration_sets_the_encryption_mark_and_never_clears_it(tmp_path):
    """An application's model marks a column encrypted (ADR 0025); an updater's dtype
    map re-registers without the key and must not strip it. Only finalization clears."""
    from metatables.api.backend.persistence.models import MetaTableColumn

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    actor = TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset())
    source = _source(actor)

    def payload(api_key_column):
        return {
            "data_source_uid": str(source.uid), "management_mode": "platform_managed",
            "physical_table_name": "vault__credential", "identifier": "vault.credential",
            "table_contract": {"physical": {}, "columns": [
                {"name": "id", "data_type": "int64", "primary_key": True}, api_key_column,
            ]},
        }

    def register(body):
        return register_catalog_entry(session=session, actor=actor, source=source, payload=body,
                                      time_indexed=False, allow_new=True)

    def mark():
        row = session.scalar(select(MetaTableColumn).where(MetaTableColumn.meta_table_uid == table.uid,
                                                           MetaTableColumn.name == "api_key"))
        contract = next(c for c in table.table_contract["columns"] if c["name"] == "api_key")
        return contract.get("encryption"), row.contract_fragment.get("encryption")

    with Session(engine) as session:
        table = register(payload({"name": "api_key", "data_type": "string"})).table
        session.commit()
        assert mark() == (None, None)
        register(payload({"name": "api_key", "data_type": "string", "encryption": {"secret": "VAULT_KEY"}}))
        session.commit()
        assert mark() == ({"secret": "VAULT_KEY"}, {"secret": "VAULT_KEY"})
        register(payload({"name": "api_key", "data_type": "string"}))
        session.commit()
        assert mark() == ({"secret": "VAULT_KEY"}, {"secret": "VAULT_KEY"})
    engine.dispose()
