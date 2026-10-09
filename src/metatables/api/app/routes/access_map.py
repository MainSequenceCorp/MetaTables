"""A namespace's access map: who reaches its tables, through which grants, and what they relate to.

It puts together what the caller could already read page by page (namespace and
table permissions, Team members it can see, visible relationships) and reveals
nothing more.
"""
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.namespaces import visible_namespace
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.platform_principals import (
    directory_candidates,
    granted_workload_candidates,
    readable_teams,
)
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    MetaTable,
    MetaTableForeignKey,
    MetaTableGrant,
    Namespace,
    NamespaceGrant,
    UpdateDependency,
    UpdateNode,
    UpdateTableDependency,
)

router = APIRouter(tags=["Namespaces"])

TABLE_LIMIT = 100


def _table(row, namespaces, writable, *, related):
    return {"uid": str(row.uid), "name": row.identifier or row.physical_table_name, "kind": row.kind,
            "namespace_uid": str(row.namespace_uid) if row.namespace_uid else None,
            "namespace_name": namespaces.get(row.namespace_uid), "related": related,
            "viewer_access": "writer" if row.uid in writable else "reader"}


def _relationships(session, actor, focus):
    """Foreign keys and updater inputs touching the focus tables, when both ends are visible."""
    upstream_node, output_node = aliased(UpdateNode), aliased(UpdateNode)
    pairs = [("foreign_key", row.source_table_uid, row.target_table_uid, row.name)
             for row in session.scalars(select(MetaTableForeignKey).where(or_(
                 MetaTableForeignKey.source_table_uid.in_(focus), MetaTableForeignKey.target_table_uid.in_(focus))))]
    pairs += [("update_input", source, target, None) for source, target in session.execute(
        select(UpdateTableDependency.upstream_table_uid, UpdateNode.output_table_uid).select_from(UpdateTableDependency)
        .join(UpdateNode, UpdateNode.uid == UpdateTableDependency.update_uid)
        .where(or_(UpdateTableDependency.upstream_table_uid.in_(focus), UpdateNode.output_table_uid.in_(focus))))]
    pairs += [("update_input", source, target, None) for source, target in session.execute(
        select(upstream_node.output_table_uid, output_node.output_table_uid).select_from(UpdateDependency)
        .join(upstream_node, upstream_node.uid == UpdateDependency.upstream_update_uid)
        .join(output_node, output_node.uid == UpdateDependency.update_uid)
        .where(or_(upstream_node.output_table_uid.in_(focus), output_node.output_table_uid.in_(focus))))]
    pairs = sorted({pair for pair in pairs if pair[1] != pair[2]}, key=lambda pair: (pair[0], str(pair[1]), str(pair[2])))
    others = {uid for _, source, target, _ in pairs for uid in (source, target)} - set(focus)
    visible = set(session.scalars(select(MetaTable.uid).where(
        MetaTable.uid.in_(others), GrantRepository.table_access_predicate(actor)))) if others else set()
    pairs = [pair for pair in pairs if {pair[1], pair[2]} - set(focus) <= visible]
    return pairs, visible


@router.get("/namespaces/{namespace_uid}/access-map/")
def namespace_access_map(namespace_uid: UUID, relationships: bool = False,
                         actor: TrustedActorFacts = Depends(trusted_actor_facts),
                         session: Session = Depends(catalog_session)):
    """Principals, Teams, grants and tables of one namespace, as the caller may see them."""
    namespace = visible_namespace(session, actor, namespace_uid)
    in_namespace = select(MetaTable).where(MetaTable.namespace_uid == namespace.uid,
                                           GrantRepository.table_access_predicate(actor))
    table_count = session.scalar(select(func.count()).select_from(in_namespace.subquery()))
    tables = list(session.scalars(in_namespace.order_by(
        func.coalesce(MetaTable.identifier, MetaTable.physical_table_name), MetaTable.uid).limit(TABLE_LIMIT)))
    focus = [table.uid for table in tables]
    pairs, related_uids = _relationships(session, actor, focus) if relationships and focus else ([], set())
    related = list(session.scalars(select(MetaTable).where(MetaTable.uid.in_(related_uids)))) if related_uids else []
    shown = focus + [table.uid for table in related]
    writable = set(session.scalars(select(MetaTable.uid).where(
        MetaTable.uid.in_(shown), GrantRepository.table_access_predicate(actor, edit=True)))) if shown else set()
    namespaces = dict(session.execute(select(Namespace.uid, Namespace.name).where(
        Namespace.uid.in_({table.namespace_uid for table in tables + related} | {namespace.uid}))).all())

    grants = [("namespace", g) for g in session.scalars(
        select(NamespaceGrant).where(NamespaceGrant.namespace_uid == namespace.uid))]
    grants += [("table", g) for g in session.scalars(
        select(MetaTableGrant).where(MetaTableGrant.meta_table_uid.in_(focus)))] if focus else []
    team_uids = sorted({g.principal_uid for _, g in grants if g.principal_kind == "team"}, key=str)
    teams, unreadable = readable_teams(team_uids)
    memberships = sorted((str(team), member) for team, team_row in teams.items() for member in team_row["members"])
    user_uids = {str(g.principal_uid) for _, g in grants if g.principal_kind == "user"}
    user_uids.update(member for _, member in memberships)
    directory_users, _ = directory_candidates()
    users = {user["uid"]: user for user in directory_users if user["uid"] in user_uids}
    users.update((user["uid"], user) for user in granted_workload_candidates(sorted(user_uids - set(users))))

    principals = [{"kind": "user", "uid": uid, "name": users[uid]["name"] if uid in users else None,
                   "identity_type": users[uid]["identity_type"] if uid in users else None}
                  for uid in sorted(user_uids)]
    principals += [{"kind": "team", "uid": str(uid), "name": teams[uid]["name"] if uid in teams else None,
                    "identity_type": None} for uid in team_uids]
    return {
        "namespace": {"uid": str(namespace.uid), "name": namespace.name},
        "viewer": {"user_uid": str(actor.user_uid), "team_uids": sorted(str(uid) for uid in actor.active_team_uids)},
        "table_count": table_count,
        "tables_truncated": table_count > len(tables),
        "tables": [_table(table, namespaces, writable, related=False) for table in tables]
        + [_table(table, namespaces, writable, related=True)
           for table in sorted(related, key=lambda row: (namespaces.get(row.namespace_uid) or "", str(row.uid)))],
        "principals": principals,
        "grants": [{"uid": str(g.uid), "target_kind": kind,
                    "target_uid": str(g.namespace_uid if kind == "namespace" else g.meta_table_uid),
                    "principal_kind": g.principal_kind, "principal_uid": str(g.principal_uid),
                    "access_level": g.access_level} for kind, g in grants],
        "memberships": [{"team_uid": team, "user_uid": member} for team, member in memberships],
        "unreadable_team_uids": [str(uid) for uid in unreadable],
        "relationships": [{"kind": kind, "source_table_uid": str(source), "target_table_uid": str(target), "name": name}
                          for kind, source, target, name in pairs],
    }
