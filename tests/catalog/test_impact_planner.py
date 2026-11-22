"""The impact pre-flight reads the catalog in sets, whatever the graph's size (issue 136)."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.impact import ACTIONS, ImpactPlanner
from metatables.api.backend.persistence.models import (
    Base,
    MetaTable,
    MetaTableForeignKey,
    MetaTableGrant,
    MetaTableNamespace,
    Namespace,
    SQLTablePolicy,
    UpdateNode,
    UpdateTableDependency,
)

USER = uuid4()


def planned(*, size, shape, action):
    """The plan for the first of ``size`` related tables, and the statements it took.

    Every third table is hidden from the caller, every one restricts another key and
    the last one's update reads the root.
    """
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    tables, namespace, source = [uuid4() for _ in range(size)], uuid4(), uuid4()
    parent = {i: i - 1 if shape == "chain" else 0 for i in range(1, size)}
    with Session(engine) as session:
        session.add(Namespace(uid=namespace, name="shared"))
        for i, uid in enumerate(tables):
            session.add(MetaTable(
                uid=uid, data_source_uid=source, kind="time_index",
                management_mode="platform_managed", schema_management_mode="backend_managed",
                provisioning_status="active", physical_schema="public", physical_table_name=f"t{i}"))
        session.flush()
        for i, uid in enumerate(tables):
            session.add(MetaTableNamespace(meta_table_uid=uid, namespace_uid=namespace, source="declared"))
            if i % 3 != 2:
                session.add(MetaTableGrant(
                    meta_table_uid=uid, principal_kind="user", principal_uid=USER, access_level="owner"))
            targets = [{"schema": "public", "table": f"t{child}", "on_delete": "cascade", "on_update": "cascade"}
                       for child, of in parent.items() if of == i]
            session.add(SQLTablePolicy(table_uid=uid, schema_name="public", table_name=f"t{i}",
                                       writable=True, cascade_targets=targets))
            if i:
                for name, rule in (("cascade", "cascade"), ("restrict", "restrict")):
                    session.add(MetaTableForeignKey(source_table_uid=uid, target_table_uid=tables[parent[i]],
                                                    name=name, on_delete=rule))
        update = UpdateNode(output_table_uid=tables[-1], update_hash="reader")
        session.add(update)
        session.flush()
        session.add(UpdateTableDependency(update_uid=update.uid, upstream_table_uid=tables[0]))
        session.commit()

    statements = []
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    with Session(engine) as session:
        plan = ImpactPlanner(session, TrustedActorFacts(USER, True, frozenset())).plan(tables[0], action)
    engine.dispose()
    return plan, len(statements), tables


@pytest.mark.parametrize("shape", ["star", "chain"])
@pytest.mark.parametrize("action", ACTIONS)
def test_statements_do_not_grow_with_the_graph(shape, action):
    _, few, _ = planned(size=4, shape=shape, action=action)
    plan, many, tables = planned(size=40, shape=shape, action=action)
    assert many == few <= 12

    nodes = [node for node in plan["nodes"] if node["type"] != "update"]
    visible = [node for node in nodes if node["type"] == "meta_table"]
    assert len(nodes) == 40
    assert {UUID(node["uid"]) for node in visible} == {uid for i, uid in enumerate(tables) if i % 3 != 2}
    assert all(node["namespaces"] == ["shared"] for node in visible)
    assert all(node.keys() == {"id", "type", "effects", "can_write"}
               for node in nodes if node["type"] == "hidden")
    assert any(edge["kind"] == "reads" for edge in plan["edges"])
