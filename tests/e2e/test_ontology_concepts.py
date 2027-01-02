"""The concepts a project names in code reach Auto Ontology (ADR 0041).

``AutoOntology`` stands in for the real one. It keeps what it is sent and refuses what the
real one refused in the ADR's live tests. Like the real one it gives everything an id of its
own, and finds it again by every id it was ever sent.
"""

from __future__ import annotations

import inspect
import json
import logging
import time
from copy import deepcopy
from itertools import count
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from metatables.api.backend.persistence import table_events
from metatables.api.backend.persistence.models import (
    Base,
    DataSource,
    Label,
    MetaTable,
    MetaTableColumn,
    MetaTableForeignKey,
    MetaTableLabel,
    Namespace,
)
from metatables.api.ontology.client import OntologyClient
from metatables.api.ontology.concepts import send_concepts
from metatables.api.ontology.connector import (
    OntologyConnector,
    physical_schemas,
    send_all,
    sent_tables,
)
from metatables.api.ontology.settings import OntologySettings

PRICE = "Alpaca Daily Stock Price"
EXAMPLE = {"name": "Last close?", "description": "The latest close.", "sql": "SELECT close FROM bars_sip"}


class AutoOntology:
    def __init__(self):
        self.databases, self.schemas, self.tables, self.columns = {}, {}, {}, {}
        self.terms, self.attributes, self.tags, self.zones, self.examples = {}, {}, {}, {}, {}
        self.imported: dict[str, str] = {}  # an id it was sent -> its own
        self.links: set[tuple[str, str]] = set()
        self.foreign_keys: set[tuple[str, str]] = set()
        self.calls: list[tuple[str, str]] = []
        self.status, self.examples_on, self._ids = None, True, count(1)

    def new(self, kind):
        return f"ao-{kind}-{next(self._ids)}"

    # What its own read of the database and its AI step make.

    def read(self, database, tables, schema="public"):
        db = next((i for i, name in self.databases.items() if name == database), None) or self.new("db")
        self.databases[db] = database
        sid = next((i for i, s in self.schemas.items() if s == (db, schema)), None) or self.new("schema")
        self.schemas[sid] = (db, schema)
        for name, columns in tables.items():
            tid = self.new("table")
            self.tables[tid] = dict(schema=sid, name=name, description="")
            for column in columns:
                self.columns[self.new("column")] = dict(table=tid, name=column, description="")

    def draft(self, name, *tables):
        term = self.new("term")
        ids = {i for i, table in self.tables.items() if table["name"] in tables}
        self.terms[term] = dict(name=name, description="Drafted.", tables=ids, tags=set())
        for cid, column in self.columns.items():
            if column["table"] in ids:
                self.attributes[self.new("attribute")] = dict(
                    term=term, name=column["name"], description="Drafted.", column=cid)
        return term

    # What a test looks at.

    def concept(self, name):
        found = [i for i, term in self.terms.items() if term["name"] == name]
        assert len(found) == 1, (name, found)
        term = self.terms[found[0]]
        return SimpleNamespace(
            id=found[0], description=term["description"],
            tables=sorted(self.tables[t]["name"] for t in term["tables"]),
            tags=sorted(self.tags[t] for t in term["tags"]),
            attributes=sorted((self.tables[self.columns[a["column"]]["table"]]["name"],
                               self.columns[a["column"]]["name"], a["name"], a["description"])
                              for a in self.attributes.values() if a["term"] == found[0]))

    def names(self):
        """The concepts its list shows: those with a table."""
        return sorted(term["name"] for term in self.terms.values() if term["tables"])

    def zone(self, name):
        [zone] = [zone for zone in self.zones.values() if zone["name"] == name]
        return sorted(self.tables[i]["name"] for i in zone["items"])

    def linked(self):
        return sorted((self.columns[column]["name"], self.terms[self.attributes[a]["term"]]["name"])
                      for column, a in self.links)

    def writes(self):
        found = [(method, path) for method, path in self.calls if method != "GET"]
        self.calls.clear()
        return found

    # Its routes.

    def __call__(self, request):
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        if self.status:
            return httpx.Response(self.status, json={"detail": "no"})
        body = json.loads(request.content) if request.content else {}
        parts = path.removeprefix("/api/").split("/")
        handler = getattr(self, f"{method.lower()}_{parts[0]}".replace("-", "_"))
        answer = handler(parts[1:], body, request)
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    @staticmethod
    def refuse(status, detail):
        return httpx.Response(status, json={"detail": detail})

    def get_datasources(self, _rest, _body, _request):
        return {"data": [{"id": i, "name": name, "pulled": None} for i, name in self.databases.items()]}

    def get_schemas(self, rest, _body, _request):
        return {"schemas": [{"id": i, "schema_name": name} for i, (db, name) in self.schemas.items()
                            if db == rest[0]]}

    def get_tables(self, rest, _body, _request):
        return {"data": [{"id": i, "name": t["name"], "description": t["description"],
                          "terms_count": sum(i in term["tables"] for term in self.terms.values())}
                         for i, t in self.tables.items() if t["schema"] == rest[0]]}

    def get_columns(self, rest, _body, _request):
        return {"data": {"columns": [{"id": i, "column_name": c["name"], "description": c["description"]}
                                     for i, c in self.columns.items() if c["table"] == rest[0]]}}

    def patch_nodes(self, rest, body, _request):
        node = self.tables.get(rest[0]) or self.columns[rest[0]]
        node["description"] = body["description"]
        return {"id": rest[0]}

    def get_terms(self, rest, _body, _request):
        if not rest:
            return {"terms": [{"id": i, "name": t["name"]} for i, t in self.terms.items() if t["tables"]]}
        term = self.terms.get(rest[0])
        if term is None:
            return self.refuse(404, "Term not found")
        if rest[1:] == ["column-attributes"]:
            return {"data": [{"id": i, "name": a["name"], "description": a["description"],
                              "primary_column": {"id": a["column"]}}
                             for i, a in self.attributes.items() if a["term"] == rest[0]]}
        return {"data": {"name": term["name"], "description": term["description"],
                         "tables": [{"id": i} for i in term["tables"]],
                         "tags": [{"id": i, "name": self.tags[i]} for i in term["tags"]]}}

    def patch_terms(self, rest, body, _request):
        (self.attributes[rest[2]] if len(rest) == 3 else self.terms[rest[0]]).update(body)
        return {"data": {"id": rest[0]}}

    def post_model(self, _rest, body, request):
        assert request.url.params["replace"] == "false"
        assert request.headers["content-type"] == "application/x-yaml"
        data, semantic = body["data_layer"], body["semantic_layer"]
        conflicts, sent = [], {kind: {} for kind in ("db", "schema", "table", "column")}
        stores = {"db": self.databases, "schema": self.schemas, "table": self.tables, "column": self.columns}

        def own(identity):
            return self.imported.get(identity, identity)

        def check(kind, stored, identity, key, path):
            if own(identity) not in stored and key in stored.values():
                conflicts.append({"kind": "natural_name_conflict", "entity_type": kind, "path": path})

        for db in data["databases"]:
            for schema in db["schemas"]:
                sent["db"][db["id"]] = lambda name=schema["database_name"]: name
                check("catalog_database", self.databases, db["id"], schema["database_name"], [db["id"]])
                sent["schema"][schema["id"]] = lambda db=db, schema=schema: (own(db["id"]), schema["name"])
                check("catalog_schema", self.schemas, schema["id"], (own(db["id"]), schema["name"]),
                      [schema["name"]])
                for table in schema["tables"]:
                    sent["table"][table["id"]] = lambda schema=schema, table=table: dict(
                        schema=own(schema["id"]), name=table["name"], description=table["description"])
                    check("catalog_table", {i: (t["schema"], t["name"]) for i, t in self.tables.items()},
                          table["id"], (own(schema["id"]), table["name"]), [table["name"]])
                    for column in table["columns"]:
                        sent["column"][column["id"]] = lambda table=table, column=column: dict(
                            table=own(table["id"]), name=column["name"], description=column["description"])
                        check("catalog_column", {i: (c["table"], c["name"]) for i, c in self.columns.items()},
                              column["id"], (own(table["id"]), column["name"]), [table["name"], column["name"]])
        shared = []
        for term in semantic["terms"]:
            check("term", {i: t["name"] for i, t in self.terms.items()}, term["id"], term["name"],
                  [term["name"]])
            for a in term["columns_attributes"]:
                stored = {i: (s["term"], s["name"], s["column"]) for i, s in self.attributes.items()}
                check("column_attribute", stored, a["id"], (own(term["id"]), a["name"], own(a["column_id"])),
                      [term["name"], a["name"]])
                if own(a["id"]) in self.attributes and (
                        self.attributes[own(a["id"])]["column"] != own(a["column_id"])):
                    shared.append(a["name"])
        if conflicts:
            return self.refuse(409, {"message": "conflicts", "conflicts": conflicts})
        if shared:
            return self.refuse(422, f"A column attribute belongs to exactly one column: {shared}")
        for key in data["foreign_keys"]:
            if not {key["source_column_id"], key["target_column_id"]} <= set(sent["column"]):
                return self.refuse(422, "foreign key to a column that is not in the document")

        def create(kind, stored, identity, value):
            if own(identity) not in stored:
                self.imported[identity] = self.new(kind)
                stored[self.imported[identity]] = value
            return own(identity)

        for kind, stored in stores.items():
            for identity, value in sent[kind].items():
                create(kind, stored, identity, value())
        self.foreign_keys |= {(own(key["source_column_id"]), own(key["target_column_id"]))
                              for key in data["foreign_keys"]}
        for term in semantic["terms"]:
            create("term", self.terms, term["id"], dict(
                name=term["name"], description=term["description"], tables=set(), tags=set()))
            self.terms[own(term["id"])]["tables"] -= {own(table) for table in sent["table"]}
        for term in semantic["terms"]:
            self.terms[own(term["id"])]["tables"] |= {own(table) for table in term["represents"]}
            for a in term["columns_attributes"]:
                create("attribute", self.attributes, a["id"], dict(
                    term=own(term["id"]), name=a["name"], description=a["description"],
                    column=own(a["column_id"])))
        for link in semantic["semantic_fks"]:
            if own(link["column_attribute_id"]) in self.attributes:
                self.links.add((own(link["column_id"]), own(link["column_attribute_id"])))
        return {"success": True, "summary": {"created": {}}}

    def get_tags(self, _rest, _body, _request):
        return {"data": [{"id": i, "name": name} for i, name in self.tags.items()]}

    def post_tags(self, rest, body, _request):
        if rest:
            self.terms[body["id"]]["tags"].add(rest[0])
            return {"data": {}}
        identity = self.new("tag")
        self.tags[identity] = body["name"]
        return {"data": {"id": identity}}

    def delete_tags(self, rest, _body, _request):
        self.terms[rest[3]]["tags"].discard(rest[0])
        return {"data": {}}

    def get_zones(self, rest, _body, request):
        assert request.url.params["uid"]
        if rest:
            return {"data": {"items": [{"id": i} for i in self.zones[rest[0]]["items"]]}}
        return {"data": [{"id": i, "name": zone["name"]} for i, zone in self.zones.items()]}

    def post_zones(self, _rest, body, _request):
        assert body["owner_id"] is None
        if any(zone["name"] == body["name"] and zone["items"] for zone in self.zones.values()):
            return self.refuse(409, "A zone with this name exists")
        identity = self.new("zone")
        self.zones[identity] = dict(name=body["name"], items=body["items"])
        return {"data": {"id": identity}}

    def patch_zones(self, rest, body, _request):
        self.zones[rest[0]]["items"] = body["items"]
        return {"data": {"id": rest[0]}}

    def get_custom_analyses(self, _rest, _body, _request):
        if not self.examples_on:
            return self.refuse(404, "Not Found")
        return {"data": [{"id": i, **example} for i, example in self.examples.items()]}

    def _example(self, identity, body):
        if any(i != identity and (e["name"] == body["name"] or e["sql"] == body["sql"])
               for i, e in self.examples.items()):
            return self.refuse(409, "An example with this name or SQL exists")
        if not any(table["name"] in body["sql"] for table in self.tables.values()):
            return self.refuse(422, "Unknown table")
        self.examples[identity] = body
        return {"data": {"id": identity}}

    def post_custom_analyses(self, _rest, body, _request):
        return self._example(self.new("example"), body)

    def put_custom_analyses(self, rest, body, _request):
        return self._example(rest[0], body)

    def delete_custom_analyses(self, rest, _body, _request):
        del self.examples[rest[0]]
        return {"data": {"id": rest[0]}}


class Catalog:
    """A catalog with one runtime database; ``deploy`` writes what a migration Job saves."""

    def __init__(self, engine, class_type="postgresql"):
        self.engine, self.source = engine, uuid4()
        with Session(engine) as session:
            session.add(DataSource(uid=self.source, created_by_user_uid=uuid4(), display_name="runtime",
                                   class_type=class_type, configuration={"database_name": "runtime"},
                                   is_runtime=True))
            session.commit()

    def deploy(self, provider, tables):
        with Session(self.engine) as session:
            def one(model, name, **values):
                row = session.scalar(select(model).where(model.name == name))
                if row is None:
                    session.add(row := model(name=name, **values))
                    session.flush()
                return row

            for name, spec in tables.items():
                table = session.scalar(select(MetaTable).where(MetaTable.physical_table_name == name))
                if table is None:
                    table = MetaTable(
                        data_source_uid=self.source, identifier=name, kind="relational",
                        management_mode="platform_managed", schema_management_mode="alembic_managed",
                        provisioning_status="active", protect_from_deletion=True,
                        physical_table_name=name, migration_provider_key=provider)
                    session.add(table)
                    session.flush()
                table.description, table.concept_name = spec.get("description"), spec.get("concept")
                table.example_queries = spec.get("examples")
                for model in (MetaTableLabel, MetaTableColumn):
                    session.query(model).filter(model.meta_table_uid == table.uid).delete()
                session.query(MetaTableForeignKey).filter_by(source_table_uid=table.uid).delete()
                for label in spec.get("labels", ()):
                    session.add(MetaTableLabel(meta_table_uid=table.uid, label_uid=one(Label, label, slug=label).uid))
                table.namespace_uid = one(
                    Namespace, spec.get("namespace", provider), data_source_uid=self.source).uid
                for position, (column, label, text) in enumerate(spec["columns"]):
                    session.add(MetaTableColumn(
                        meta_table_uid=table.uid, name=column, label=label, description=text,
                        data_type="string", backend_type="TEXT", ordinal_position=position,
                        nullable=True, primary_key=position == 0, unique=False))
                for column, target, target_column in spec.get("references", ()):
                    session.add(MetaTableForeignKey(
                        source_table_uid=table.uid, name=f"fk_{name}_{column}", source_columns=[column],
                        target_columns=[target_column], target_table_uid=session.scalar(
                            select(MetaTable.uid).where(MetaTable.physical_table_name == target))))
            session.commit()

    def table(self, name):
        with Session(self.engine) as session:
            return session.scalar(select(MetaTable).where(MetaTable.physical_table_name == name))


def project(**changes):
    """Two price tables with one concept, the stocks they refer to, and a technical table."""
    price = [("asset", None, "The stock."), ("close", "Close", "Closing price.")]
    tables = {
        "stocks": dict(concept="Stock", description="One row per stock.",
                       columns=[("asset", "Ticker", "The stock's ticker.")]),
        "bars_sip": dict(concept=PRICE, description="Adjusted prices.", labels=["equities", "prices"],
                         examples=[EXAMPLE], references=[("asset", "stocks", "asset")], columns=price),
        "bars_iex": dict(concept=PRICE, description="Raw prices.", labels=["equities"],
                         references=[("asset", "stocks", "asset")], columns=price),
        "sync_runs": dict(description="Runs of the sync.", columns=[("uid", "UID", "")]),
    }
    for name, values in changes.items():
        tables[name] = {**tables[name], **values}
    return tables


def columns_of(tables):
    return {name: [column for column, *_rest in spec["columns"]] for name, spec in tables.items()}


@pytest.fixture
def world(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    catalog, ontology = Catalog(engine), AutoOntology()
    client = OntologyClient(OntologySettings(url="http://auto-ontology", token="token"),
                            transport=httpx.MockTransport(ontology))

    def deploy(tables=None, provider="alpaca"):
        catalog.deploy(provider, project() if tables is None else tables)
        ontology.calls.clear()
        with Session(engine) as session:
            return send_concepts(client, session, provider)

    try:
        yield SimpleNamespace(engine=engine, catalog=catalog, ontology=ontology, client=client, deploy=deploy)
    finally:
        client.close()
        engine.dispose()


def test_a_first_deployment_creates_what_the_code_declares(world):
    ontology = world.ontology

    assert world.deploy()

    assert ontology.names() == [PRICE, "Stock"]
    price = ontology.concept(PRICE)
    assert price.tables == ["bars_iex", "bars_sip"]
    assert price.description == "Raw prices.\n\nAdjusted prices."
    # A foreign key column is a link to the other concept, not an attribute.
    assert price.attributes == [("bars_iex", "close", "Close", "Closing price."),
                                ("bars_sip", "close", "Close", "Closing price.")]
    assert ontology.linked() == [("asset", "Stock"), ("asset", "Stock")]
    assert price.tags == ["equities", "prices"]
    assert ontology.zone("alpaca") == ["bars_iex", "bars_sip", "stocks", "sync_runs"]
    assert list(ontology.examples.values()) == [EXAMPLE]
    # A table without a concept name is known with its description, and has no concept.
    assert {t["name"]: t["description"] for t in ontology.tables.values()}["sync_runs"] == "Runs of the sync."


def test_the_same_deployment_again_changes_nothing(world):
    def everything():
        ontology = world.ontology
        return deepcopy([ontology.tables, ontology.columns, ontology.terms, ontology.attributes,
                         ontology.tags, ontology.zones, ontology.examples, ontology.links])

    world.deploy()
    before, state = everything(), world.catalog.table("bars_sip").ontology_sent

    world.deploy()

    assert world.ontology.writes() == [("POST", "/api/model/import")]
    assert everything() == before
    assert world.catalog.table("bars_sip").ontology_sent == state


def test_recording_what_was_sent_is_no_change_to_the_table(world):
    world.catalog.deploy("alpaca", project())
    before, seen = world.catalog.table("bars_sip"), []
    table_events.subscribe(seen.append)
    try:
        with Session(world.engine) as session:
            assert send_concepts(world.client, session, "alpaca")
    finally:
        table_events.unsubscribe(seen.append)

    after = world.catalog.table("bars_sip")
    assert before.ontology_sent is None and after.ontology_sent["tags"] == ["equities", "prices"]
    assert after.updated_at == before.updated_at and seen == []


def test_the_code_wins_over_edits_and_leaves_what_people_added(world):
    world.deploy()
    ontology = world.ontology
    concept = ontology.concept(PRICE)
    ontology.terms[concept.id].update(name="Renamed by hand", description="Edited by hand.")
    for attribute in ontology.attributes.values():
        attribute["name"] = "Edited by hand"
    ontology.tags["people"] = "reviewed"
    ontology.terms[concept.id]["tags"].add("people")
    ontology.examples["people"] = {"name": "Mine", "description": "", "sql": "SELECT 1 FROM stocks"}
    ontology.read("runtime", {"added_by_hand": ["id"]})
    [zone] = ontology.zones.values()
    zone["items"].append(next(i for i, t in ontology.tables.items() if t["name"] == "added_by_hand"))

    world.deploy(project(bars_sip=dict(labels=[], examples=None), bars_iex=dict(labels=["iex"])))

    price = ontology.concept(PRICE)
    assert price.id == concept.id and price.description == "Raw prices.\n\nAdjusted prices."
    assert {name for _t, _c, name, _d in price.attributes} == {"Close"}
    assert price.tags == ["iex", "reviewed"]
    assert list(ontology.examples) == ["people"]
    assert "added_by_hand" in ontology.zone("alpaca")


def test_tables_it_already_read_and_drafted_concepts_are_reused(world):
    ontology = world.ontology
    ontology.read("runtime", columns_of(project()))
    drafts = [ontology.draft("Sip Bar", "bars_sip"), ontology.draft("Iex Bar", "bars_iex"),
              ontology.draft("Sync Run", "sync_runs")]
    nodes = set(ontology.tables)

    world.deploy()

    assert set(ontology.tables) == nodes  # no second copy of a table
    assert {t["name"]: t["description"] for t in ontology.tables.values()}["bars_iex"] == "Raw prices."
    price = ontology.concept(PRICE)
    assert price.id in drafts[:2] and price.tables == ["bars_iex", "bars_sip"]
    # The other draft lost its table; the draft of a table the code names no concept for stays.
    assert ontology.names() == [PRICE, "Stock", "Sync Run"]
    assert world.ontology.concept("Sync Run").description == "Drafted."


def test_a_concept_renamed_in_code_is_renamed_there(world):
    world.deploy()
    before = world.ontology.concept(PRICE).id

    world.deploy(project(bars_sip=dict(concept="Daily Price"), bars_iex=dict(concept="Daily Price")))

    assert world.ontology.names() == ["Daily Price", "Stock"]
    assert world.ontology.concept("Daily Price").id == before


def test_a_table_moves_between_concepts_and_out_of_them(world):
    world.deploy()
    world.deploy(project(bars_iex=dict(concept="Raw Price"), stocks=dict(concept=None)))

    assert world.ontology.names() == [PRICE, "Raw Price"]
    assert world.ontology.concept(PRICE).tables == ["bars_sip"]
    assert world.ontology.concept("Raw Price").tables == ["bars_iex"]

    # Named again, the concept that lost its tables is used again.
    world.deploy()
    assert world.ontology.names() == [PRICE, "Stock"]
    assert world.ontology.concept(PRICE).tables == ["bars_iex", "bars_sip"]


def test_a_renamed_table_stays_in_its_concept(world):
    world.deploy()
    before = world.ontology.concept(PRICE).id
    tables = project()
    tables["bars_sip"]["columns"] = [*tables["bars_sip"]["columns"], ("volume", "Volume", "Traded shares.")]
    world.deploy(tables)  # this attribute is added to a concept Auto Ontology has

    with Session(world.engine) as session:  # a revision renamed the table: its MetaTable stays
        session.scalar(select(MetaTable).where(MetaTable.physical_table_name == "bars_sip")
                       ).physical_table_name = "bars_all"
        session.commit()
    tables["bars_all"] = tables.pop("bars_sip")
    world.deploy(tables)

    price = world.ontology.concept(PRICE)
    assert price.id == before and "bars_all" in price.tables
    assert [name for table, _c, name, _d in price.attributes if table == "bars_all"] == ["Close", "Volume"]


def test_a_name_that_was_given_up_can_be_used_again(world):
    def deploy(sip, iex):
        world.deploy(project(bars_sip=dict(concept=sip), bars_iex=dict(concept=iex)))
        return {name: world.ontology.concept(name).tables for name in {sip, iex}}

    world.deploy()
    assert deploy("Daily Price", "Daily Price") == {"Daily Price": ["bars_iex", "bars_sip"]}
    renamed = world.ontology.concept("Daily Price").id

    # The old name is now another concept's, for one of the same tables.
    assert deploy("Daily Price", PRICE) == {"Daily Price": ["bars_sip"], PRICE: ["bars_iex"]}
    assert world.ontology.concept("Daily Price").id == renamed
    raw = world.ontology.concept(PRICE).id

    # A concept that was left without tables keeps its name, and is used again with it.
    assert deploy("Daily Price", "Daily Price") == {"Daily Price": ["bars_iex", "bars_sip"]}
    assert deploy(PRICE, "Daily Price") == {"Daily Price": ["bars_iex"], PRICE: ["bars_sip"]}
    assert world.ontology.concept(PRICE).id == raw


def test_two_concepts_that_swap_their_names_need_another_name_first(world, caplog):
    def deploy(sip, iex):
        world.deploy(project(bars_sip=dict(concept=sip), bars_iex=dict(concept=iex)))
        return {name: world.ontology.concept(name).tables for name in world.ontology.names() if name != "Stock"}

    apart = deploy("Adjusted", "Raw")
    assert deploy("Raw", "Adjusted") == deploy("Raw", "Adjusted") == apart
    assert "'Raw' of alpaca was refused" in caplog.text and "'Adjusted' of alpaca was refused" in caplog.text

    deploy("Raw", "Exchange")
    assert deploy("Raw", "Exchange") == {"Raw": ["bars_sip"], "Exchange": ["bars_iex"]}
    assert deploy("Raw", "Adjusted") == {"Raw": ["bars_sip"], "Adjusted": ["bars_iex"]}


def test_a_concept_someone_imports_later_is_left_alone(world):
    world.deploy()
    ontology, node = world.ontology, {t["name"]: i for i, t in world.ontology.tables.items()}
    ontology.terms["theirs"] = dict(name="Market Overview", description="Theirs.", tags=set(),
                                    tables={node["bars_sip"], node["stocks"]})
    theirs = deepcopy(ontology.terms["theirs"])

    world.deploy()
    world.deploy(project(bars_sip=dict(concept="Adjusted Price"), stocks=dict(concept=None)))

    assert ontology.terms["theirs"] == theirs
    assert ontology.names() == ["Adjusted Price", PRICE, "Market Overview"]
    assert ontology.concept(PRICE).tables == ["bars_iex"]


def test_a_name_that_is_still_in_use_waits_for_the_next_deployment(world, caplog):
    world.deploy(project(bars_iex=dict(concept="Raw Price")))
    price, raw = world.ontology.concept(PRICE).id, world.ontology.concept("Raw Price").id
    renamed = project(bars_sip=dict(concept="Raw Price"), bars_iex=dict(concept="Exchange Price"))

    world.deploy(renamed)
    assert "'Raw Price' of alpaca was refused" in caplog.text
    assert world.ontology.concept("Exchange Price").id == raw
    assert world.ontology.concept(PRICE).tables == ["bars_sip"]  # it keeps the concept it has

    world.deploy(renamed)
    assert world.ontology.concept("Raw Price").id == price
    assert world.ontology.names() == ["Exchange Price", "Raw Price", "Stock"]


def test_an_auto_ontology_that_was_reset_gets_everything_again(world):
    world.deploy()
    world.ontology.__init__()
    world.ontology.read("runtime", columns_of(project()))
    world.ontology.draft("Sip Bar", "bars_sip")
    world.deploy()
    assert world.ontology.names() == [PRICE, "Stock"]
    assert world.ontology.concept(PRICE).tags == ["equities", "prices"]
    assert world.ontology.zone("alpaca") == ["bars_iex", "bars_sip", "stocks", "sync_runs"]
    assert list(world.ontology.examples.values()) == [EXAMPLE]


def test_a_name_another_project_uses_is_refused_and_the_rest_arrives(world, caplog):
    world.deploy()
    stocks = world.ontology.concept("Stock")
    orders = {"binance_coins": dict(concept="Stock", description="Coins.", columns=[("coin", "Coin", "")]),
              "binance_orders": dict(concept="Binance Order", description="Orders.",
                                     columns=[("uid", "UID", "")])}

    with caplog.at_level(logging.WARNING):
        world.deploy(orders, provider="binance")

    assert world.ontology.concept("Stock") == stocks
    assert world.ontology.concept("Binance Order").tables == ["binance_orders"]
    assert "'Stock' of binance was refused" in caplog.text and "binance_coins" in caplog.text
    assert "concept" not in (world.catalog.table("binance_coins").ontology_sent or {})


def test_a_name_only_the_import_knows_is_taken_is_left_out_too(world, caplog):
    # Its list does not show a concept without tables, and the name is still taken.
    world.ontology.terms["empty"] = dict(name="Stock", description="", tables=set(), tags=set())

    world.deploy()

    assert world.ontology.names() == [PRICE]
    assert world.ontology.calls.count(("POST", "/api/model/import")) == 2
    assert "'Stock' of alpaca was refused" in caplog.text


def test_a_concept_drafted_over_two_projects_is_not_taken_twice(world):
    alpaca = {"alpaca_orders": dict(concept="Alpaca Order", description="A.", columns=[("uid", "UID", "")])}
    binance = {"binance_orders": dict(concept="Binance Order", description="B.", columns=[("uid", "UID", "")])}
    world.ontology.read("runtime", columns_of({**alpaca, **binance}))
    draft = world.ontology.draft("Order", "alpaca_orders", "binance_orders")

    world.deploy(alpaca)
    world.deploy(binance, provider="binance")
    world.deploy(alpaca)

    assert world.ontology.concept("Alpaca Order").id == draft
    assert world.ontology.concept("Alpaca Order").tables == ["alpaca_orders"]
    assert world.ontology.concept("Binance Order").tables == ["binance_orders"]


def test_a_foreign_key_to_another_projects_table(world):
    library = {"asset": dict(concept="Asset", description="Assets.", columns=[("uid", "UID", "")],
                             namespace="markets")}
    orders = {"orders": dict(concept="Order", description="Orders.", references=[("asset_uid", "asset", "uid")],
                             columns=[("uid", "UID", ""), ("asset_uid", "Asset", "The asset.")])}
    world.catalog.deploy("markets", library)

    world.deploy(orders, provider="shop")  # Auto Ontology does not have the table yet
    assert world.ontology.foreign_keys == set() and world.ontology.linked() == []

    world.deploy(library, provider="markets")
    asset = world.ontology.concept("Asset")
    world.deploy(orders, provider="shop")
    assert len(world.ontology.foreign_keys) == 1 and world.ontology.linked() == [("asset_uid", "Asset")]
    assert world.ontology.concept("Asset") == asset


def test_two_projects_share_a_namespaces_zone(world):
    world.deploy()
    binance = {"coins": dict(description="Coins.", concept="Coin", columns=[("uid", "UID", "")],
                             namespace="alpaca")}
    world.ontology.read("runtime", columns_of(binance))

    world.deploy(binance, provider="binance")
    assert world.ontology.zone("alpaca") == ["bars_iex", "bars_sip", "coins", "stocks", "sync_runs"]

    binance["coins"]["namespace"] = "crypto"
    world.deploy(binance, provider="binance")
    assert world.ontology.zone("alpaca") == ["bars_iex", "bars_sip", "stocks", "sync_runs"]
    assert world.ontology.zone("crypto") == ["coins"]


def test_examples_are_updated_removed_and_refused_one_by_one(world, caplog):
    wrong = {"name": "Wrong", "description": "No such table.", "sql": "SELECT 1 FROM nowhere"}
    world.deploy(project(bars_sip=dict(examples=[wrong, EXAMPLE])))
    assert list(world.ontology.examples.values()) == [EXAMPLE]
    assert "'Wrong' of table bars_sip was refused: Unknown table" in caplog.text

    changed = {**EXAMPLE, "sql": "SELECT max(close) FROM bars_sip"}
    world.deploy(project(bars_sip=dict(examples=[changed])))
    assert list(world.ontology.examples.values()) == [changed]

    world.deploy(project(bars_sip=dict(examples=None)))
    assert world.ontology.examples == {}
    assert "examples" not in world.catalog.table("bars_sip").ontology_sent


def test_examples_that_are_switched_off_stop_nothing_else(world):
    world.ontology.examples_on = False
    world.deploy()
    assert world.ontology.names() == [PRICE, "Stock"] and world.ontology.examples == {}


def test_a_project_without_concepts_sends_nothing(world):
    plain = {"ledger": dict(description="Accounts.", columns=[("uid", "UID", "")])}
    assert not world.deploy(plain, provider="ledger")
    assert world.ontology.calls == []


def test_a_database_it_cannot_read_is_not_sent(tmp_path, world):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'other.sqlite'}")
    Base.metadata.create_all(engine)
    try:
        Catalog(engine, class_type="mysql").deploy("alpaca", project())
        with Session(engine) as session:
            assert not send_concepts(world.client, session, "alpaca")
    finally:
        engine.dispose()
    assert world.ontology.calls == []


def test_the_import_can_never_replace(world):
    """``replace=true``, the route's default, deletes every concept the import does not name."""
    assert list(inspect.signature(OntologyClient.import_model).parameters) == ["self", "model"]
    world.deploy()  # the stand-in accepts an import only with replace=false
    assert ("POST", "/api/model/import") in world.ontology.calls


@pytest.fixture
def connector(world):
    connector = OntologyConnector(world.client, lambda: lambda: Session(world.engine),
                                  settle=0.05, retries=(0.05, 0.05))
    connector.start()
    yield connector
    connector.stop()
    connector._thread.join(5)


def wait_for(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "it did not happen"
        time.sleep(0.01)


def test_a_deployment_is_sent_in_the_background_once(world, connector):
    world.catalog.deploy("alpaca", project())
    for _batch in range(3):  # a large project is finalized in several requests
        table_events.announce_deployment("alpaca")

    wait_for(lambda: world.catalog.table("bars_sip").ontology_sent is not None)
    time.sleep(0.2)
    assert world.ontology.calls.count(("POST", "/api/model/import")) == 1


def test_an_outage_is_tried_again_and_a_refusal_is_not(world, connector, caplog):
    world.catalog.deploy("alpaca", project())
    wait_for(lambda: connector._pending.empty())
    world.ontology.calls.clear()
    world.ontology.status = 503
    table_events.announce_deployment("alpaca")
    wait_for(lambda: "next try in" in caplog.text)
    world.ontology.status = None
    wait_for(lambda: world.ontology.names() == [PRICE, "Stock"])
    wait_for(lambda: world.catalog.table("bars_sip").ontology_sent is not None)

    world.ontology.calls.clear()
    world.ontology.status = 403
    table_events.announce_deployment("alpaca")
    wait_for(lambda: "needs the role admin" in caplog.text)
    time.sleep(0.2)
    assert len(world.ontology.calls) == 1


def test_the_daily_job_sends_what_differs_and_then_nothing(world):
    """What was not sent, as the description of a table read only later, is sent once a day."""
    plain = {"ledger": dict(description="Balances.", columns=[("uid", "UID", "Row id."), ("note", "Note", "")]),
             "unread": dict(description="Not shared.", columns=[("uid", "UID", "Row id.")])}
    world.catalog.deploy("books", plain)
    world.catalog.deploy("alpaca", project())
    world.ontology.read("runtime", {"ledger": ["uid", "note"]})

    def send():
        with Session(world.engine) as session:
            return send_all(world.client, session, retries=())

    assert send() == {"descriptions": 2, "projects": 1, "refused": 0}
    assert {t["name"]: t["description"] for t in world.ontology.tables.values()}["ledger"] == "Balances."
    assert sorted(c["description"] for c in world.ontology.columns.values() if c["name"] == "uid") == ["", "Row id."]
    assert world.ontology.names() == [PRICE, "Stock"]
    world.ontology.writes()
    assert send() == {"descriptions": 0, "projects": 1, "refused": 0}
    assert world.ontology.writes() == [("POST", "/api/model/import")]


def test_the_daily_job_waits_while_another_import_runs(world, monkeypatch, caplog):
    world.catalog.deploy("alpaca", project())
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        world.ontology.status = None if len(waits) == 2 else 503

    monkeypatch.setattr(time, "sleep", sleep)
    world.ontology.status = 503
    with Session(world.engine) as session:
        assert send_all(world.client, session)["projects"] == 1
    assert waits == [5.0, 15.0] and caplog.text.count("next try") == 2


def test_one_refused_project_does_not_keep_back_the_others(world, monkeypatch):
    from metatables.api.ontology import connector as sending

    world.catalog.deploy("alpaca", project())
    world.catalog.deploy("books", {"ledger": dict(concept="Ledger", description="", columns=[("uid", "UID", "")])})
    real = sending.send_concepts

    def send(client, session, provider):
        if provider == "alpaca":
            raise sending.OntologyRefused("no", status=422)
        return real(client, session, provider)

    monkeypatch.setattr(sending, "send_concepts", send)
    with Session(world.engine) as session:
        assert send_all(world.client, session) == {"descriptions": 0, "projects": 1, "refused": 1}
    assert world.ontology.names() == ["Ledger"]


def test_a_read_lists_the_schemas_and_every_table_sent_with_concepts(world):
    """Auto Ontology forgets a table that a read does not list, so those it was sent are listed."""
    world.catalog.deploy("alpaca", project())
    world.catalog.deploy("books", {"ledger": dict(description="Balances.", columns=[("uid", "UID", "")])})
    with Session(world.engine) as session:
        assert physical_schemas(session) == ["public"]
        found = sent_tables(session)
    assert sorted(name for _, name in found) == ["bars_iex", "bars_sip", "stocks", "sync_runs"]
    assert found["public", "bars_sip"] == [("asset", "TEXT", True), ("close", "TEXT", True)]
