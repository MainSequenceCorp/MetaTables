"""Send the concepts a project names in its code to Auto Ontology (ADR 0041).

Every deployment sends everything again and changes only what differs, so sending twice
changes nothing. The code is the source: an edit made there by hand is overwritten. What
people added there themselves stays, because ``MetaTable.ontology_sent`` records what
MetaTables put there, and only that is ever taken out.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import null, select, update
from sqlalchemy.orm import Session

from metatables.api.backend.persistence.models import (
    DataSource,
    Label,
    MetaTable,
    MetaTableColumn,
    MetaTableForeignKey,
    MetaTableLabel,
    Namespace,
)
from metatables.api.ontology.client import (
    Attribute,
    CatalogColumn,
    CatalogTable,
    Concept,
    ConceptsRefused,
    Model,
    ModelColumn,
    ModelConcept,
    ModelTable,
    OntologyClient,
    OntologyRefused,
)

logger = logging.getLogger(__name__)

POSTGRESQL = ("postgresql", "timescale_db")
_IDS = uuid5(NAMESPACE_URL, "metatables/ontology")
Name = tuple[str, str]  # a table's schema and name


def _id(*parts: Any) -> str:
    """The same id for the same thing. Auto Ontology finds what it has by every id it was ever
    sent, also after a rename, so an id is never used for something else."""
    return str(uuid5(_IDS, "\x1f".join(str(part) for part in parts)))


@dataclass(frozen=True)
class Column:
    name: str
    label: str
    description: str
    type: str
    nullable: bool
    unique: bool
    primary_key: bool


@dataclass(frozen=True)
class ForeignKey:
    name: str
    columns: tuple[str, ...]
    target: Name
    target_columns: tuple[str, ...]


@dataclass(frozen=True)
class Table:
    uid: UUID
    key: Name
    description: str
    concept: str | None
    examples: tuple[dict[str, str], ...]
    labels: tuple[str, ...]
    namespace: str | None
    columns: tuple[Column, ...]
    foreign_keys: tuple[ForeignKey, ...]
    sent: dict[str, Any]


@dataclass(frozen=True)
class Project:
    """What the catalog holds for one migration provider's tables."""

    provider: str
    database: str
    tables: tuple[Table, ...]
    others_concepts: frozenset[str] = frozenset()  # ids of concepts other projects sent


def load_project(session: Session, provider: str) -> Project | None:
    """The provider's tables, or None when none has or had anything for Auto Ontology."""
    rows = list(session.scalars(select(MetaTable).where(
        MetaTable.migration_provider_key == provider,
        MetaTable.provisioning_status == "active",
        MetaTable.schema_management_mode == "alembic_managed",
    ).order_by(MetaTable.physical_schema, MetaTable.physical_table_name)))
    version_tables = {row.alembic_version_meta_table_uid for row in rows}
    rows = [row for row in rows if row.uid not in version_tables]
    if not any(row.concept_name or row.example_queries or row.ontology_sent for row in rows):
        return None
    source = session.get(DataSource, rows[0].data_source_uid)
    if source is None or source.class_type not in POSTGRESQL:
        logger.info("concepts of %s were not sent: Auto Ontology reads only PostgreSQL here", provider)
        return None
    schema = source.configuration.get("default_schema") or "public"
    rows = [row for row in rows if row.data_source_uid == source.uid]
    uids = [row.uid for row in rows]
    labels, columns, foreign_keys = defaultdict(list), defaultdict(list), defaultdict(list)
    for uid, name in session.execute(
            select(MetaTableLabel.meta_table_uid, Label.name).join(Label, Label.uid == MetaTableLabel.label_uid)
            .where(MetaTableLabel.meta_table_uid.in_(uids)).order_by(Label.name)):
        labels[uid].append(name)
    for row in session.scalars(select(MetaTableColumn).where(MetaTableColumn.meta_table_uid.in_(uids))
                               .order_by(MetaTableColumn.meta_table_uid, MetaTableColumn.ordinal_position)):
        columns[row.meta_table_uid].append(Column(
            name=row.name, label=(row.label or "").strip() or row.name,
            description=(row.description or "").strip(), type=row.backend_type or row.data_type or "",
            nullable=row.nullable, unique=row.unique, primary_key=row.primary_key))
    for key, target in session.execute(
            select(MetaTableForeignKey, MetaTable)
            .join(MetaTable, MetaTable.uid == MetaTableForeignKey.target_table_uid)
            .where(MetaTableForeignKey.source_table_uid.in_(uids))
            .order_by(MetaTableForeignKey.name)):
        foreign_keys[key.source_table_uid].append(ForeignKey(
            name=key.name or "", columns=tuple(key.source_columns),
            target=(target.physical_schema or schema, target.physical_table_name),
            target_columns=tuple(key.target_columns)))
    names = {uid: name for uid, name in session.execute(
        select(MetaTable.uid, Namespace.name).join(Namespace, Namespace.uid == MetaTable.namespace_uid)
        .where(MetaTable.uid.in_(uids)))}
    others = session.scalars(select(MetaTable.ontology_sent).where(
        MetaTable.ontology_sent.is_not(None), MetaTable.uid.not_in(uids)))
    return Project(provider=provider, database=source.configuration["database_name"],
                   others_concepts=frozenset(
                       str(state["concept"]) for state in others if (state or {}).get("concept")), tables=tuple(
        Table(uid=row.uid, key=(row.physical_schema or schema, row.physical_table_name),
              description=(row.description or "").strip(), concept=row.concept_name,
              examples=tuple(row.example_queries or ()), labels=tuple(labels[row.uid]),
              namespace=names.get(row.uid), columns=tuple(columns[row.uid]),
              foreign_keys=tuple(foreign_keys[row.uid]), sent=dict(row.ontology_sent or {}))
        for row in rows))


def save_sent(session: Session, project: Project, sent: dict[UUID, dict[str, Any]]) -> None:
    """Record what was sent. It is no change to the table, so nothing else hears about it."""
    for table in project.tables:
        if sent[table.uid] != table.sent:
            session.execute(
                update(MetaTable).where(MetaTable.uid == table.uid)
                .values(ontology_sent=sent[table.uid] or null(), updated_at=MetaTable.updated_at)
                .execution_options(synchronize_session=False))
    session.commit()


def _before(table: Table) -> list[str]:
    """The concepts MetaTables put the table in: the last one, then those before it."""
    return [*([table.sent["concept"]] if table.sent.get("concept") else []), *table.sent.get("former", ())]


@dataclass
class _Known:
    """What Auto Ontology already has of the tables a project sends or points at."""

    database_id: str | None = None
    schemas: dict[str, str] = field(default_factory=dict)
    database: dict[Name, CatalogTable] = field(default_factory=dict)  # every table of the database
    tables: dict[Name, CatalogTable] = field(default_factory=dict)
    columns: dict[Name, dict[str, CatalogColumn]] = field(default_factory=dict)
    concepts: dict[str, Concept] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)  # every concept's id -> name
    attributes: dict[str, list[Attribute]] = field(default_factory=dict)

    def left(self, project: Project, name: str) -> set[str]:
        """Concepts of that name that this project's tables were in, and that have no table now."""
        return {concept_id for table in project.tables for concept_id in _before(table)
                if (found := self.concepts.get(concept_id)) and found.name == name and not found.tables}

    def placed(self, table: Table) -> bool:
        """Auto Ontology still has the concept MetaTables sent for the table before."""
        return table.sent.get("concept") in self.concepts

    def of_table(self, node_id: str) -> list[Concept]:
        return sorted((c for c in self.concepts.values() if node_id in c.tables),
                      key=lambda c: (c.name, c.concept_id))


def _read_catalog(client: OntologyClient, project: Project) -> _Known:
    known = _Known(database_id=client.databases().get(project.database))
    if known.database_id is not None:
        known.schemas = client.schemas(known.database_id)
        known.database = {(schema, table.name): table for schema, schema_id in sorted(known.schemas.items())
                          for table in client.tables(schema_id)}
    return known


def _read(client: OntologyClient, project: Project) -> _Known:
    known = _read_catalog(client, project)
    wanted = {table.key for table in project.tables}
    wanted |= {key.target for table in project.tables for key in table.foreign_keys}
    for key in sorted(wanted & set(known.database)):
        known.tables[key] = known.database[key]
        known.columns[key] = client.columns(known.database[key].node_id)
    known.names = client.concept_names()
    # The concepts sent before are read first. The others are read only while a table is
    # in more concepts than those.
    before = list(dict.fromkeys(concept_id for table in project.tables for concept_id in _before(table)))
    for concept_id in [*before, *(c for c in sorted(known.names) if c not in before)]:
        if concept_id not in before and all(
                table.concepts is not None and len(known.of_table(table.node_id)) >= table.concepts
                for table in known.tables.values()):
            break
        concept = client.concept(concept_id)
        if concept is not None:
            known.concepts[concept_id] = concept
    for concept_id, concept in known.concepts.items():
        if concept_id in before or concept.tables & {t.node_id for t in known.tables.values()}:
            known.attributes[concept_id] = client.attributes(concept_id)
    return known


def _entries(project: Project, known: _Known, named: dict[str, list[Table]]) -> dict[str, Concept]:
    """The existing concept each named one updates; each is used at most once.

    That is the concept sent before or, for tables sent for the first time, one that has them
    already, as the AI step drafts it. One with the same name is preferred, then one sent
    before. A concept another project sent is that project's, also while it has these tables.
    """
    found: dict[str, Concept] = {}

    def candidates(name):
        tables = named[name]
        sent = {table.sent.get("concept") for table in tables} | known.left(project, name)
        nodes = {known.tables[table.key].node_id for table in tables if table.key in known.tables}
        first = {known.tables[table.key].node_id for table in tables
                 if table.key in known.tables and not known.placed(table)}
        for concept in known.concepts.values():
            if concept.concept_id in project.others_concepts:
                continue
            ours = concept.concept_id in sent or concept.name == name
            if concept.tables & (nodes if ours else first) or (
                    concept.concept_id in sent and concept.name == name):
                yield (concept.name != name, concept.concept_id not in sent,
                       -len(concept.tables & nodes), concept.name, concept.concept_id), concept

    for same_name in (True, False):
        for name in named:
            used = {concept.concept_id for concept in found.values()}
            options = sorted((rank, concept) for rank, concept in candidates(name)
                             if concept.concept_id not in used and (concept.name == name or not same_name)
                             ) if name not in found else []
            if options:
                found[name] = options[0][1]
    return found


def _build(project: Project, known: _Known, named: dict[str, list[Table]],
           entries: dict[str, Concept]) -> Model:
    """The import that creates what is missing, with Auto Ontology's ids for what is not."""
    own = {table.key: table for table in project.tables}

    def table_id(key: Name) -> str:
        return known.tables[key].node_id if key in known.tables else _id(project.database, *key)

    def column_id(key: Name, name: str) -> str:
        found = known.columns.get(key, {}).get(name)
        return found.node_id if found else _id(project.database, *key, name)

    schemas = {schema: known.schemas.get(schema) or _id(project.database, schema)
               for schema in dict.fromkeys(table.key[0] for table in project.tables)}
    model = Model(database_id=known.database_id or _id(project.database), database=project.database,
                  schemas=schemas)
    for table in project.tables:
        model.tables.append(ModelTable(
            node_id=table_id(table.key), schema=table.key[0], name=table.key[1],
            description=table.description, primary_key=[c.name for c in table.columns if c.primary_key],
            columns=[ModelColumn(node_id=column_id(table.key, c.name), name=c.name, description=c.description,
                                 type=c.type, nullable=c.nullable, unique=c.unique) for c in table.columns]))

    concept_of = {table.key: name for name, tables in named.items() for table in tables}
    ids = {name: entries[name].concept_id if name in entries
           else str(uuid4()) for name in named}
    others: dict[str, ModelConcept] = {}  # concepts that are not this project's, sent unchanged
    pointed: dict[Name, ModelTable] = {}  # other projects' tables

    def attribute_id(key: Name, column: str) -> str:
        """The attribute of one of this project's columns, in its concept."""
        concept = ids[concept_of[key]]
        node = column_id(key, column)
        for attribute in known.attributes.get(concept, ()):
            if attribute.column_id == node:
                return attribute.attribute_id
        return _id(concept, "attribute", node)

    def link(table: Table, target: Name, target_column: str) -> str | None:
        """The other concept's attribute a foreign key column links to."""
        if target in concept_of:
            if concept_of[target] == concept_of[table.key]:
                return None  # a concept is not linked to itself
            if any(target_column in key.columns for key in own[target].foreign_keys):
                return None  # the column is itself a link there
            return attribute_id(target, target_column)
        if target not in known.tables:
            return None
        for concept in known.of_table(known.tables[target].node_id):
            if concept.concept_id in ids.values():
                continue
            for attribute in known.attributes.get(concept.concept_id, ()):
                if attribute.column_id == column_id(target, target_column):
                    entry = others.setdefault(concept.concept_id, ModelConcept(
                        concept_id=concept.concept_id, name=concept.name,
                        description=concept.description, tables=[]))
                    if attribute not in entry.attributes:
                        entry.attributes.append(attribute)
                    return attribute.attribute_id
        return None

    for table in project.tables:
        for key in table.foreign_keys:
            if key.target not in own:
                there = known.columns.get(key.target, {})
                if not set(key.target_columns) <= set(there):
                    continue  # Auto Ontology does not have it yet: a later deployment sends it
                schemas.setdefault(key.target[0], known.schemas.get(key.target[0], ""))
                other = pointed.setdefault(key.target, ModelTable(
                    node_id=table_id(key.target), schema=key.target[0], name=key.target[1],
                    description=known.tables[key.target].description))
                for name in key.target_columns:
                    if name not in {column.name for column in other.columns}:
                        other.columns.append(ModelColumn(node_id=there[name].node_id, name=name,
                                                         description=there[name].description))
            model.foreign_keys += [
                (column_id(table.key, source), column_id(key.target, target), key.name)
                for source, target in zip(key.columns, key.target_columns)]
    model.tables += pointed.values()

    for name, tables in named.items():
        concept = ModelConcept(
            concept_id=ids[name], name=name, tables=[table_id(table.key) for table in tables],
            description="\n\n".join(table.description for table in tables if table.description))
        for table in tables:
            for column in table.columns:
                links = [found for key in table.foreign_keys
                         for source, target in zip(key.columns, key.target_columns) if source == column.name
                         if (found := link(table, key.target, target)) is not None]
                node = column_id(table.key, column.name)
                if links:
                    model.links += [(node, found) for found in dict.fromkeys(links)]
                else:
                    concept.attributes.append(Attribute(
                        attribute_id=attribute_id(table.key, column.name), name=column.label,
                        description=column.description, column_id=node))
        model.concepts.append(concept)

    # The import sets which of the sent tables a sent concept has. So a concept that is not one
    # of the named ones keeps them, except a table MetaTables had put there, and one that is
    # sent for the first time and had a drafted concept. A refused name moves no table.
    sent_ids = {table.node_id for table in model.tables}
    for concept in known.concepts.values():
        if concept.concept_id in ids.values():
            continue
        gone = {table_id(table.key) for table in project.tables
                if (table.key in concept_of and not known.placed(table))
                or (table.sent.get("concept") == concept.concept_id
                    and (table.key in concept_of or table.concept is None))}
        if concept.tables & gone or concept.concept_id in others:
            entry = others.setdefault(concept.concept_id, ModelConcept(
                concept_id=concept.concept_id, name=concept.name, description=concept.description, tables=[]))
            entry.tables = sorted((concept.tables & sent_ids) - gone)
    model.concepts += others.values()
    return model


def send_project(client: OntologyClient, project: Project, sent: dict[UUID, dict[str, Any]]) -> None:
    """Send one project. ``sent`` is kept to what each table has there, also when this fails."""
    known = _read(client, project)
    named: dict[str, list[Table]] = defaultdict(list)
    for table in project.tables:
        if table.concept:
            named[table.concept].append(table)
    entries = _entries(project, known, named)
    refused: set[str] = set()
    while True:
        # Auto Ontology keeps one concept per name, and refuses the whole import for one.
        taken = {name: concept_id for concept_id, name in known.names.items()}
        refused |= {name for name in named if name in taken
                    and taken[name] != getattr(entries.get(name), "concept_id", None)}
        kept = {name: tables for name, tables in named.items() if name not in refused}
        model = _build(project, known, kept, {name: entries[name] for name in kept if name in entries})
        try:
            client.import_model(model)
            break
        except ConceptsRefused as exc:
            if not exc.names & set(kept):
                raise
            refused |= exc.names & set(kept)
    for name in sorted(refused):
        logger.warning(
            "concept %r of %s was refused: Auto Ontology already has one with that name. Tables: %s",
            name, project.provider, ", ".join(table.key[1] for table in named[name]))

    _describe(client, project, known)
    live = _created(client, project, kept, entries, known)
    for name in kept:
        if name in entries:
            _update(client, entries[name], next(c for c in model.concepts if c.name == name),
                    known.attributes.get(entries[name].concept_id, ()))
    _tags(client, project, kept, live, known, sent)
    complete = all(table.key in known.tables for table in project.tables)
    _zones(client, project, known.database if complete else _read_catalog(client, project).database, sent)
    _examples(client, project, sent)


def _describe(client: OntologyClient, project: Project, known: _Known) -> None:
    """Descriptions of tables Auto Ontology had: the import sets those of new tables only."""
    for table in project.tables:
        found = known.tables.get(table.key)
        if found is None:
            continue
        if table.description and table.description != found.description:
            client.describe(found.node_id, table.description)
        for column in table.columns:
            there = known.columns[table.key].get(column.name)
            if there is not None and column.description and column.description != there.description:
                client.describe(there.node_id, column.description)


def _created(client: OntologyClient, project: Project, kept: dict[str, list[Table]],
             entries: dict[str, Concept], known: _Known) -> dict[str, Concept]:
    """Each concept this project has in Auto Ontology now, by name."""
    live = {name: entries[name] for name in kept if name in entries}
    if missing := [name for name in kept if name not in live]:
        ids = {name: concept_id for concept_id, name in client.concept_names().items()}
        for name in missing:
            concept = client.concept(ids[name]) if name in ids else None
            if concept is None:
                raise OntologyRefused(f"concept {name!r} of {project.provider} was sent and is not there",
                                      status=404)
            live[name] = concept
    return live


def _update(client: OntologyClient, entry: Concept, wanted: ModelConcept, attributes) -> None:
    """Overwrite what differs from the code. What the code leaves empty is not erased."""
    changes = {key: value for key, value in (("name", wanted.name), ("description", wanted.description))
               if value and value != getattr(entry, key)}
    if changes:
        client.update_concept(entry.concept_id, changes)
    there = {attribute.attribute_id: attribute for attribute in attributes}
    for attribute in wanted.attributes:
        found = there.get(attribute.attribute_id)
        if found is None:
            continue  # the import created it
        changes = {key: getattr(attribute, key) for key in ("name", "description")
                   if getattr(attribute, key) and getattr(attribute, key) != getattr(found, key)}
        if changes:
            client.update_attribute(entry.concept_id, attribute.attribute_id, changes)


def _tags(client: OntologyClient, project: Project, kept: dict[str, list[Table]], live: dict[str, Concept],
          known: _Known, sent: dict[UUID, dict[str, Any]]) -> None:
    """A concept's tags are its tables' labels. Only a tag MetaTables added is taken off."""
    before: dict[str, set[str]] = defaultdict(set)
    for table in project.tables:
        before[str(table.sent.get("concept"))] |= set(table.sent.get("tags") or ())
    ids = client.tags() if any(table.labels for tables in kept.values() for table in tables) else {}
    for name, tables in kept.items():
        concept, added = live[name], before[live[name].concept_id]
        wanted = {label for table in tables for label in table.labels}
        new, gone = wanted - set(concept.tags), (added - wanted) & set(concept.tags)
        for label in sorted(gone):
            client.remove_tag(concept.tags[label], concept.concept_id)
        for table in tables:
            state = sent[table.uid]
            _keep(state, "former", [c for c in _before(table) if c != concept.concept_id and c in known.concepts])
            state["concept"] = concept.concept_id
            _keep(state, "tags", sorted((added | new) & set(table.labels)))
        for label in sorted(new):
            if label not in ids:
                ids[label] = client.create_tag(label)
            client.add_tag(ids[label], concept.concept_id)
    for table in project.tables:
        if table.concept is None and "concept" in sent[table.uid]:
            # The id stays, to find the concept again if the code names it once more.
            sent[table.uid].pop("tags", None)


def _keep(state: dict[str, Any], key: str, value: Any) -> None:
    if value:
        state[key] = value
    else:
        state.pop(key, None)


def _zones(client: OntologyClient, project: Project, nodes: dict[Name, CatalogTable],
           sent: dict[UUID, dict[str, Any]]) -> None:
    """Each namespace is a zone with its tables. Who is in a zone is not MetaTables' to say."""
    wanted: dict[str, set[str]] = defaultdict(set)
    added: dict[str, set[str]] = defaultdict(set)  # zone id -> tables MetaTables added before
    ours = {nodes[table.key].node_id: table for table in project.tables}
    for node, table in ours.items():
        if table.namespace is not None:
            wanted[table.namespace].add(node)
        for zone_id in table.sent.get("zones") or ():
            added[zone_id].add(node)
    if not wanted and not added:
        return
    zones = client.zones()
    database = {table.node_id for table in nodes.values()}
    items = {zone_id: client.zone_items(zone_id) for zone_id, name in zones if name in wanted or zone_id in added}
    chosen: dict[str, str] = {}
    for namespace, tables in sorted(wanted.items()):
        # A zone's name is unique only within a database, and one without tables has none.
        options = sorted((zone_id for zone_id, name in zones if name == namespace
                          and (zone_id in added or not items[zone_id] or database & set(items[zone_id]))),
                         key=lambda zone_id: (zone_id not in added, zone_id))
        if options:
            chosen[namespace] = options[0]
            continue
        try:
            zone_id = client.create_zone(namespace, sorted(tables))
        except OntologyRefused as exc:
            logger.warning("zone %r of %s was refused: %s", namespace, project.provider, exc.detail or exc)
            continue
        chosen[namespace], items[zone_id] = zone_id, sorted(tables)
        added[zone_id] |= tables
    target = {zone_id: wanted[namespace] for namespace, zone_id in chosen.items()}
    for zone_id, current in items.items():
        tables = target.get(zone_id, set())
        gone = added[zone_id] - tables
        new = tables - set(current)
        if new or gone & set(current):
            client.set_zone_items(zone_id, [item for item in current if item not in gone] + sorted(new))
        added[zone_id] = (added[zone_id] - gone) | new
    for node, table in ours.items():
        _keep(sent[table.uid], "zones", sorted(zone_id for zone_id, tables in added.items()
                                               if node in tables and zone_id in items))


def _examples(client: OntologyClient, project: Project, sent: dict[UUID, dict[str, Any]]) -> None:
    """Example queries are sent as written. One the code no longer has is removed."""
    before = {name: example_id for table in project.tables
              for name, example_id in (table.sent.get("examples") or {}).items()}
    if not before and not any(table.examples for table in project.tables):
        return
    there = client.examples()
    if there is None:
        logger.info("example queries of %s were not sent: they are switched off", project.provider)
        return
    by_id, by_name = {e.example_id: e for e in there}, {e.name: e for e in there}
    declared = {example["name"] for table in project.tables for example in table.examples}
    for name in sorted(set(before) - declared):
        if before[name] in by_id:
            client.delete_example(before[name])
    done: set[str] = set()
    for table in project.tables:
        state: dict[str, str] = {}
        for example in table.examples:
            name = example["name"]
            try:
                if name in done:
                    raise OntologyRefused("another table has an example with this name", status=409)
                done.add(name)
                found = by_id.get(before.get(name, ""))
                if found is None and name in by_name and by_name[name].sql == example["sql"]:
                    found = by_name[name]  # sent before, without the answer being recorded
                if found is None:
                    state[name] = client.create_example(**example)
                    continue
                state[name] = found.example_id
                if any(getattr(found, key) != value for key, value in example.items()):
                    client.replace_example(found.example_id, **example)
            except OntologyRefused as exc:
                logger.warning("example query %r of table %s was refused: %s", name, table.key[1],
                               exc.detail or exc)
        _keep(sent[table.uid], "examples", state)


def send_concepts(client: OntologyClient, session: Session, provider: str) -> bool:
    """Send what the catalog holds for one provider; False when it has nothing to send."""
    project = load_project(session, provider)
    session.rollback()  # no transaction stays open while Auto Ontology answers
    if project is None:
        return False
    sent = {table.uid: dict(table.sent) for table in project.tables}
    try:
        send_project(client, project, sent)
    finally:
        save_sent(session, project, sent)
    return True
