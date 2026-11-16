"""Relevance and latency of table search on catalogs of thousands of tables (ADR 0018)."""

from __future__ import annotations

import random
import statistics
import time
from itertools import product
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, insert
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    Base,
    Label,
    MetaTable,
    MetaTableColumn,
    MetaTableLabel,
    MetaTableNamespace,
    utc_now,
)
from metatables.api.backend.search.index import refresh_search_documents

ASSETS = [("bond", "government bonds"), ("equity", "equities"), ("fx", "currencies"),
          ("commodity", "commodities"), ("swap", "interest rate swaps"), ("future", "futures"),
          ("option", "listed options"), ("credit", "credit default swaps"), ("fund", "mutual funds"),
          ("mortgage", "mortgage pools")]
# The prices description avoids the word "price": those tables are found through their columns.
KINDS = [
    ("prices", "End-of-day valuations", [("clean_price", "Clean price", "Price excluding accrued interest."),
                                         ("dirty_price", "Dirty price", "Price including accrued interest.")]),
    ("volumes", "Traded volumes", [("traded_volume", "Traded volume", "Units traded in the session.")]),
    ("positions", "Holdings", [("quantity", "Quantity", "Units held."),
                               ("market_value", "Market value", "Value in the reporting currency.")]),
    ("ratings", "Agency ratings", [("rating", "Rating", "Long-term agency rating.")]),
    ("yields", "Yield curves", [("yield_to_maturity", "Yield to maturity", "Annual yield in percent.")]),
    ("returns", "Daily performance", [("total_return", "Total return", "Return in percent.")]),
    ("risk", "Risk measures", [("value_at_risk", "Value at risk", "One-day 99% loss.")]),
    ("flows", "Fund flows", [("net_flow", "Net flow", "Subscriptions minus redemptions.")]),
]
REGIONS = [("mexican", "mexico"), ("brazilian", "brazil"), ("japanese", "japan"),
           ("european", "europe"), ("american", "usa")]
VENDORS = ["valmer", "banxico", "refinitiv", "ice", "factset", "morningstar", "markit", "spglobal",
           "moodys", "fitch", "cme", "nasdaq", "lseg"]


def generated_tables(count):
    combinations = product(VENDORS, ASSETS, KINDS, REGIONS)
    for number, (vendor, asset, kind, region) in zip(range(count), combinations):
        columns = [("time_index", "Observation date", "Business day, at 00:00 UTC."),
                   ("instrument_id", "Instrument", "Vendor instrument identifier."), *kind[2]]
        yield dict(
            identifier=f"{vendor}.dataset_{number:05d}",
            description=f"One row per instrument per day. {kind[1]} of {region[0].title()} {asset[1]} from {vendor}.",
            labels=[asset[0], region[1], kind[0]],
            columns=[SimpleNamespace(name=name, data_type="float64", label=label, description=text, logical_name=None)
                     for name, label, text in columns],
            query=f"{region[0]} {asset[0]} {kind[0]}",
            group=(asset[0], kind[0], region[0]),
        )


def build_catalog(path, count):
    engine = create_engine(f"sqlite+pysqlite:///{path}")
    Base.metadata.create_all(engine)
    user_uid, source_uid, now = uuid4(), uuid4(), utc_now()
    tables = list(generated_tables(count))
    with Session(engine) as session:
        namespace, _ = CatalogRepository(session).get_or_create_namespace(name="bench")
        GrantRepository(session).set_namespace_grant(namespace_uid=namespace.uid, principal_kind="user",
                                                     principal_uid=user_uid,
                                                     role="data_viewer")
        for table in tables:
            table["uid"] = uuid4()
        session.execute(insert(MetaTable), [dict(
            uid=table["uid"], data_source_uid=source_uid,
            identifier=table["identifier"], description=table["description"], kind="relational",
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active", physical_schema="", physical_table_name=table["identifier"],
            table_contract={}, contract_version="relational-table.v1", introspection_snapshot={},
            protect_from_deletion=False, created_at=now, updated_at=now,
        ) for table in tables])
        session.execute(insert(MetaTableNamespace), [dict(
            meta_table_uid=table["uid"], namespace_uid=namespace.uid, source="declared", created_at=now,
        ) for table in tables])
        labels = {name: uuid4() for table in tables for name in table["labels"]}
        session.execute(insert(Label), [dict(uid=uid, name=name, slug=name, description="", color="",
                                             is_active=True, created_at=now) for name, uid in labels.items()])
        session.execute(insert(MetaTableLabel), [dict(uid=uuid4(), label_uid=labels[name], meta_table_uid=table["uid"])
                                                 for table in tables for name in table["labels"]])
        session.execute(insert(MetaTableColumn), [dict(
            uid=uuid4(), meta_table_uid=table["uid"], name=column.name, data_type=column.data_type,
            nullable=True, primary_key=False, unique=False, ordinal_position=position,
            label=column.label, description=column.description, contract_fragment={},
        ) for table in tables for position, column in enumerate(table["columns"])])
        # Bulk statements bypass flush events, as an import of thousands of tables might.
        refresh_search_documents(session, [table["uid"] for table in tables])
        session.commit()
    return engine, user_uid, tables


@pytest.fixture
def scaled(tmp_path, stub_source_metadata):
    clients = []

    def start(count):
        engine, user_uid, tables = build_catalog(tmp_path / f"catalog-{count}.sqlite", count)

        def sessions():
            with Session(engine) as session:
                yield session

        app = create_app(RuntimeConfig(local_mode=False))
        app.dependency_overrides[catalog_session] = sessions
        app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user_uid)
        client = TestClient(app)
        client.__enter__()
        clients.append((client, engine))
        return client, tables

    yield start
    for client, engine in clients:
        client.__exit__(None, None, None)
        engine.dispose()


def test_recall_at_ten_on_two_thousand_tables(scaled):
    http, tables = scaled(2000)
    targets = random.Random(17).sample(tables, 60)
    found = 0
    for target in targets:
        response = http.get("/meta-tables/search/", params={"q": target["query"], "limit": 10})
        assert response.status_code == 200, response.text
        identifiers = [item["table"]["identifier"] for item in response.json()["results"]]
        found += target["identifier"] in identifiers
        assert len(identifiers) == 10
    assert found / len(targets) >= 0.95


def test_column_words_find_tables_whose_description_lacks_them(scaled):
    http, tables = scaled(2000)
    response = http.get("/meta-tables/search/", params={"q": "mexican bond prices", "limit": 10})
    results = response.json()["results"]
    expected = {table["identifier"] for table in tables if table["group"] == ("bond", "prices", "mexican")}
    assert {item["table"]["identifier"] for item in results[:len(expected)]} == expected
    assert results[0]["matched_columns"] == ["clean_price", "dirty_price"]


def test_search_latency_at_five_thousand_visible_tables(scaled):
    http, tables = scaled(5000)
    assert http.get("/meta-tables/search/", params={"q": "warm the cache"}).status_code == 200
    timings = []
    for target in random.Random(5).sample(tables, 20):
        started = time.perf_counter()
        response = http.get("/meta-tables/search/", params={"q": target["query"]})
        timings.append(time.perf_counter() - started)
        assert response.status_code == 200
    assert statistics.median(timings) < 0.5, timings
