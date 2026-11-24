"""The installed client uploads through HTTP; catalog grants govern every engine."""

from types import SimpleNamespace
from urllib.parse import urlsplit

import pandas as pd

from metatables import TimeIndexTableUpdate
from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import TimeIndexTable
from metatables.api.backend.persistence.updates import UpdateRepository
from metatables.models import base


def test_client_chunk_read_grants_and_authoritative_statistics(
    api_client, source, physical_table, monkeypatch
):
    from metatables.client import transport, upload
    from metatables.client.transfer import DEFAULT_LIMITS

    # Since #106 an upload asks the API's runtime context for its transfer limits, through
    # a request this test does not route to its API (MetaTables #142).
    monkeypatch.setattr(upload, "effective_transfer_limits", lambda resource: DEFAULT_LIMITS)
    with api_client.factory() as session:
        table = CatalogRepository(session).register_table(
            TableRegistration(
                data_source_uid=source.uid,
                physical_schema=source.connection.default_schema,
                physical_table_name=physical_table.name,
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
                table_contract={
                    "physical": {
                        "schema": source.connection.default_schema,
                        "table_name": physical_table.name,
                    },
                    "columns": [
                        dict(name="at", data_type="datetime", nullable=False, primary_key=True),
                        dict(name="symbol", data_type="string", nullable=False, primary_key=True),
                        dict(name="value", data_type="float64", nullable=True),
                    ],
                },
                time_index=TimeIndexSpec(
                    time_index_name="at",
                    index_names=("at", "symbol"),
                    columns_by_name={"at": "datetime", "symbol": "string", "value": "float64"},
                ),
            )
        )
        update = UpdateRepository(session).register_update(
            output_table_uid=table.uid, update_hash="contract_update", build_configuration={}
        )
        table_uid, update_uid = table.uid, update.uid
        GrantRepository(session).set_table_grant(
            table_uid=table_uid,
            principal_kind="user",
            principal_uid=api_client.user,
            role="owner",
        )
        session.commit()
    api_client.app.dependency_overrides[trusted_actor_facts] = lambda: TrustedActorFacts(
        api_client.user, True, frozenset(), False
    )
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setattr(TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object()))
    def request(*, r_type, url, payload=None, **kwargs):
        return api_client.http.request(
            r_type, urlsplit(url).path, json=(payload or {}).get("json"),
            params=(payload or {}).get("params"),
        )
    monkeypatch.setattr(base, "make_request", request)
    monkeypatch.setattr(base, "data_request", request)
    monkeypatch.setattr(transport, "data_request", request)
    monkeypatch.setattr(upload, "data_request", request)
    TimeIndexTableUpdate.post_data_frame_in_chunks(
        pd.DataFrame(
            [
                dict(at="2026-01-01T00:00:00Z", symbol="A", value=1),
                dict(at="2026-01-02T00:00:00Z", symbol="A", value=2),
            ]
        ),
        chunk_size=1,
        table_update=SimpleNamespace(uid=str(update_uid)),
        index_names=["at", "symbol"],
        time_index_name="at",
    )
    route = f"/time-index-meta-tables/{table_uid}/get-data-between-dates-from-remote/"
    read = api_client.http.post(route, json={})
    assert read.status_code == 200 and read.json()["returned_count"] == 2, read.text
    with api_client.factory() as session:
        assert (
            session.get(TimeIndexTable, table_uid)
            .index_stats["index_progress"]["A"]
            .startswith("2026-01-02")
        )
        GrantRepository(session).set_table_grant(
            table_uid=table_uid,
            principal_kind="user",
            principal_uid=api_client.user,
            role="data_viewer",
        )
        session.commit()
    upload = f"/time-index-table-updates/{update_uid}/insert-data-into-table/"
    assert api_client.http.post(upload, json={"data": "untrusted"}).status_code == 404
    assert api_client.http.post(route, json={}).status_code == 200
    with api_client.factory() as session:
        GrantRepository(session).revoke_table_grant(
            table_uid=table_uid, principal_kind="user", principal_uid=api_client.user
        )
        session.commit()
    assert api_client.http.post(route, json={}).status_code == 404
