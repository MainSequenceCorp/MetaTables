"""Table search ranks only visible tables, by keywords and meaning (ADR 0018)."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from metatables import MetaTable, TableSearchResult
from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.labels import LabelRepository
from metatables.api.backend.persistence.models import (
    Base,
    MetaTableSearchDocument,
    MetaTableSearchVector,
)
from metatables.api.backend.search.documents import document_chunks
from metatables.api.backend.search.embeddings import normalized, set_embedder
from metatables.api.backend.search.index import embed_pending
from metatables.api.backend.search.text import terms

TABLES = {
    "valmer_mx_sovereign_eod": dict(
        namespace="valmer", labels=["fixed-income", "mexico"], time_index=True, visible=True,
        description="Daily end-of-day valuations of Mexican government debt (M Bonos, Udibonos and CETES).",
        columns=[("valuation_date", "datetime", "Valuation date", "Business day the values apply to."),
                 ("isin", "string", "ISIN", "Bond identifier."),
                 ("clean_price", "float64", "Clean price", "Price excluding accrued interest."),
                 ("dirty_price", "float64", "Dirty price", "Clean price plus accrued interest.")]),
    "fx_spot": dict(
        namespace="markets", labels=["fx"], time_index=True, visible=True,
        description="Daily spot exchange rates of currencies against the US dollar.",
        columns=[("time_index", "datetime", "Observation time", "UTC close."),
                 ("currency", "string", "Currency", "ISO code."),
                 ("rate", "float64", "Rate", "Units of currency per US dollar.")]),
    "secret_bond_prices": dict(
        namespace="markets", labels=["fixed-income"], time_index=True, visible=False,
        description="Bond prices of Mexican government bonds.",
        columns=[("time_index", "datetime", "Time", "UTC."), ("bond", "string", "Bond", "Bond."),
                 ("bond_price", "float64", "Bond price", "Bond price.")]),
    "ledger_accounts": dict(
        namespace="ledger", labels=["accounting"], time_index=False, visible=True,
        description="Accounts whose balances the ledger observes.",
        columns=[("uid", "uuid", "Account UID", "Stable account identity."),
                 ("name", "string", "Name", "Account name.")]),
    "equity_closes": dict(
        namespace="markets", labels=["equities"], time_index=False, visible=True,
        description="Daily equity closes.",
        columns=[("symbol", "string", "Symbol", "Ticker."),
                 ("close_price", "float64", "Close price", "Closing price in USD.")]),
}


def seed(session, user_uid):
    catalog, grants, labels = CatalogRepository(session), GrantRepository(session), LabelRepository(session)
    source_uid, uids = uuid4(), {}
    for name, spec in TABLES.items():
        namespace, _ = catalog.get_or_create_namespace(name=spec["namespace"])
        first = spec["columns"][0][0]
        table = catalog.register_table(TableRegistration(
            data_source_uid=source_uid, physical_table_name=name, identifier=name,
            namespace_uid=namespace.uid, description=spec["description"],
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active",
            table_contract={"physical": {"table_name": name}, "columns": [
                {"name": column, "data_type": kind, "label": label, "description": text}
                for column, kind, label, text in spec["columns"]]},
            time_index=TimeIndexSpec(
                time_index_name=first, index_names=(first, spec["columns"][1][0]),
                columns_by_name={first: "datetime", spec["columns"][1][0]: "string"}, cadence="1d",
            ) if spec["time_index"] else None,
        ))
        labels.mutate_target(kind="meta_table", target_uid=table.uid, mode="replace", names=spec["labels"])
        if spec["visible"]:
            grants.set_table_grant(table_uid=table.uid, principal_kind="user", principal_uid=user_uid,
                                   can_view=True, can_edit=name == "ledger_accounts")
        uids[name] = table.uid
    return uids


@pytest.fixture
def search_api(tmp_path, stub_source_metadata):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    user_uid = uuid4()
    with Session(engine) as session:
        uids = seed(session, user_uid)
        session.commit()

    def sessions():
        with Session(engine) as session:
            yield session

    app = create_app(RuntimeConfig(local_mode=False))
    app.dependency_overrides[catalog_session] = sessions
    caller = {"value": AdmittedCaller(user_uid=user_uid)}
    app.dependency_overrides[admit_request] = lambda: caller["value"]
    try:
        with TestClient(app) as http:
            yield SimpleNamespace(http=http, engine=engine, uids=uids, user_uid=user_uid, caller=caller,
                                  factory=lambda: Session(engine))
    finally:
        set_embedder(None)
        engine.dispose()


def identifiers(response):
    assert response.status_code == 200, response.text
    return [item["table"]["identifier"] for item in response.json()["results"]]


def test_every_table_gets_a_document_in_its_registration_transaction(search_api):
    with Session(search_api.engine) as session:
        documents = dict(session.execute(select(
            MetaTableSearchDocument.meta_table_uid, MetaTableSearchDocument.document)).all())
    assert set(documents) == set(search_api.uids.values())
    valmer = documents[search_api.uids["valmer_mx_sovereign_eod"]]
    assert "Labels: fixed-income, mexico" in valmer and "Time index: valuation_date, cadence 1d" in valmer
    assert "clean_price (float64): Clean price. Price excluding accrued interest." in valmer


def test_columns_and_description_rank_together_and_hidden_tables_never_appear(search_api):
    response = search_api.http.get("/meta-tables/search/", params={"q": "bond prices"})
    found = identifiers(response)
    assert found[0] == "valmer_mx_sovereign_eod"
    assert "secret_bond_prices" not in found
    body = response.json()
    assert body["semantic"] is False and body["count"] == len(found)
    assert body["results"][0]["matched_columns"] == ["clean_price", "dirty_price"]
    assert identifiers(search_api.http.get("/meta-tables/search/", params={"q": "secret"})) == []


def test_time_index_alias_filters_and_validation(search_api):
    found = identifiers(search_api.http.get("/time-index-meta-tables/search/", params={"q": "daily prices"}))
    assert "equity_closes" not in found and "valmer_mx_sovereign_eod" in found
    found = identifiers(search_api.http.get("/meta-tables/search/", params={"q": "daily", "namespace": "markets"}))
    assert set(found) == {"fx_spot", "equity_closes"}
    assert search_api.http.get("/meta-tables/search/").status_code == 422
    assert search_api.http.get("/meta-tables/search/", params={"q": "x", "limit": 0}).status_code == 422
    assert len(identifiers(search_api.http.get("/meta-tables/search/", params={"q": "daily", "limit": 1}))) == 1


def test_metadata_edits_are_searchable_after_commit(search_api):
    uid = search_api.uids["ledger_accounts"]
    assert identifiers(search_api.http.get("/meta-tables/search/", params={"q": "receivables"})) == []
    response = search_api.http.patch(f"/meta-tables/{uid}/", json={
        "description": "Customer receivables and payables.", "labels": ["accounting", "credit"]})
    assert response.status_code == 200, response.text
    assert identifiers(search_api.http.get("/meta-tables/search/", params={"q": "receivables"})) == ["ledger_accounts"]
    assert identifiers(search_api.http.get("/meta-tables/search/", params={"q": "credit"})) == ["ledger_accounts"]
    response = search_api.http.patch(f"/meta-tables/{uid}/", json={"labels": []})
    assert response.status_code == 200, response.text
    assert identifiers(search_api.http.get("/meta-tables/search/", params={"q": "credit"})) == []


def test_namespace_description_is_written_by_its_writers_and_searchable(search_api):
    with Session(search_api.engine) as session:
        namespace = CatalogRepository(session).get_or_create_namespace(name="valmer")[0]
    path = f"/namespaces/{namespace.uid}/"
    # Reading a table in the namespace shows the namespace but does not allow editing it.
    assert search_api.http.patch(path, json={"description": "Vendor of valuation vectors."}).status_code == 403
    with Session(search_api.engine) as session:
        GrantRepository(session).set_namespace_grant(
            namespace_uid=namespace.uid, principal_kind="user", principal_uid=search_api.user_uid,
            can_view=True, can_edit=True)
        session.commit()
    response = search_api.http.patch(path, json={"description": "Vendor of valuation vectors."})
    assert response.status_code == 200, response.text
    assert response.json()["description"] == "Vendor of valuation vectors."
    assert identifiers(search_api.http.get("/meta-tables/search/", params={"q": "vendor vectors"})) == [
        "valmer_mx_sovereign_eod"]


class ConceptEmbedder:
    """Deterministic stand-in for the model: words map onto a few shared concepts."""

    model = "test/concepts"
    CONCEPTS = [{"bond", "debt", "bono", "sovereign", "treasuri"}, {"price", "valuat", "close"},
                {"currenc", "exchang", "dollar", "fx"}, {"account", "ledger", "balanc"}]

    def _vector(self, text):
        found = set(terms(text))
        return [float(len(found & concept)) for concept in self.CONCEPTS] + [0.01]

    def documents(self, texts):
        return normalized([self._vector(text) for text in texts])

    def query(self, text):
        return normalized([self._vector(text)])[0]


def test_meaning_ranking_finds_tables_without_shared_words_and_ignores_stale_vectors(search_api):
    embedder = ConceptEmbedder()
    set_embedder(embedder)
    while embed_pending(search_api.factory, embedder):
        pass
    response = search_api.http.get("/meta-tables/search/", params={"q": "treasuries"})
    found = identifiers(response)
    assert response.json()["semantic"] is True
    assert found[0] == "valmer_mx_sovereign_eod" and "secret_bond_prices" not in found
    assert response.json()["results"][0]["matched_columns"] == []

    uid = search_api.uids["valmer_mx_sovereign_eod"]
    with Session(search_api.engine) as session:
        GrantRepository(session).set_table_grant(table_uid=uid, principal_kind="user",
                                                 principal_uid=search_api.user_uid, can_view=True, can_edit=True)
        session.commit()
    assert search_api.http.patch(f"/meta-tables/{uid}/", json={"description": "Daily quotes."}).status_code == 200
    assert "valmer_mx_sovereign_eod" not in identifiers(
        search_api.http.get("/meta-tables/search/", params={"q": "treasuries"}))
    assert embed_pending(search_api.factory, embedder) == 1
    assert identifiers(search_api.http.get("/meta-tables/search/", params={"q": "treasuries"}))[0] == (
        "valmer_mx_sovereign_eod")
    with Session(search_api.engine) as session:
        document = session.get(MetaTableSearchDocument, uid)
        vectors = session.scalars(select(MetaTableSearchVector).where(
            MetaTableSearchVector.meta_table_uid == uid).order_by(MetaTableSearchVector.chunk)).all()
    assert (document.vector_model, document.vector_document_hash) == (embedder.model, document.document_hash)
    assert [vector.chunk for vector in vectors] == list(range(len(document_chunks(document.document))))
    assert all(vector.document_hash == document.document_hash for vector in vectors)
    assert np.frombuffer(vectors[0].vector, dtype="<f4").shape == (5,)


def test_client_search_returns_ranked_tables(search_api, monkeypatch):
    from metatables import models

    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: object()))
    monkeypatch.setattr(MetaTable, "_sdk_owned_query_context", classmethod(lambda cls, operation: {}))
    monkeypatch.setattr(models, "make_request", lambda *, r_type, url, payload=None, **_kwargs: (
        search_api.http.request(r_type, urlsplit(url).path, params=(payload or {}).get("params"))))
    result = MetaTable.search("bond prices", limit=3)
    assert isinstance(result, TableSearchResult) and result.semantic is False
    assert isinstance(result.hits[0].table, MetaTable)
    assert result.hits[0].table.identifier == "valmer_mx_sovereign_eod"
    assert result.hits[0].matched_columns == ["clean_price", "dirty_price"]
    assert len(result.hits) <= 3
    with pytest.raises(ValueError):
        MetaTable.search(" ")
