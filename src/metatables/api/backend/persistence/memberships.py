"""A table's namespaces (ADR 0028): the reads and writes every caller shares.

A table can be in any number of namespaces. Callers own the transaction and the
authorization; nothing here decides who may add or remove a membership.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.orm import Session, aliased

from metatables.api.backend.persistence.models import (
    GrantAudit,
    MetaTable,
    MetaTableNamespace,
    Namespace,
)

SOURCES = ("declared", "manual")


def in_namespace(namespace_uid, table_uid=None):
    """SQL: the table is in ``namespace_uid`` (a value or a column of the enclosing query)."""
    membership = aliased(MetaTableNamespace)
    table_uid = MetaTable.uid if table_uid is None else table_uid
    return exists(select(membership.meta_table_uid).where(
        membership.meta_table_uid == table_uid, membership.namespace_uid == namespace_uid))


def in_any_namespace(table_uid=None):
    """SQL: the table is in at least one namespace."""
    membership = aliased(MetaTableNamespace)
    table_uid = MetaTable.uid if table_uid is None else table_uid
    return exists(select(membership.meta_table_uid).where(membership.meta_table_uid == table_uid))


def in_namespace_where(condition, table_uid=None):
    """SQL: the table is in a namespace that satisfies ``condition``.

    ``condition`` takes the namespace entity and returns a predicate. The entity is an
    alias, so an enclosing query that also reads namespaces cannot capture it.
    """
    membership, namespace = aliased(MetaTableNamespace), aliased(Namespace)
    table_uid = MetaTable.uid if table_uid is None else table_uid
    return exists(select(membership.meta_table_uid).join(
        namespace, namespace.uid == membership.namespace_uid).where(
        membership.meta_table_uid == table_uid, condition(namespace)))


def namespaces_by_table(session: Session, table_uids: Iterable[UUID]) -> dict[UUID, list[dict]]:
    """Each table's namespaces as ``{uid, name, source}``, ordered by name."""
    table_uids = list(table_uids)
    found: dict[UUID, list[dict]] = defaultdict(list)
    if table_uids:
        for table_uid, uid, name, source in session.execute(
                select(MetaTableNamespace.meta_table_uid, Namespace.uid, Namespace.name, MetaTableNamespace.source)
                .join(Namespace, Namespace.uid == MetaTableNamespace.namespace_uid)
                .where(MetaTableNamespace.meta_table_uid.in_(table_uids))
                .order_by(Namespace.name, Namespace.uid)):
            found[table_uid].append({"uid": str(uid), "name": name, "source": source})
    return {uid: found.get(uid, []) for uid in table_uids}


def names_by_table(session: Session, table_uids: Iterable[UUID]) -> dict[UUID, list[str]]:
    """Each table's namespace names, ordered."""
    return {uid: [row["name"] for row in rows]
            for uid, rows in namespaces_by_table(session, table_uids).items()}


def namespace_names(session: Session, table_uid: UUID) -> list[str]:
    return [row["name"] for row in namespaces_by_table(session, [table_uid])[table_uid]]


def namespace_uids(session: Session, table_uid: UUID) -> list[UUID]:
    return list(session.scalars(select(MetaTableNamespace.namespace_uid).where(
        MetaTableNamespace.meta_table_uid == table_uid)))


def tables_in(session: Session, namespace_uid: UUID) -> list[UUID]:
    return list(session.scalars(select(MetaTableNamespace.meta_table_uid).where(
        MetaTableNamespace.namespace_uid == namespace_uid)))


def _audit(session, table_uid, namespace_uid, previous, new, actor_user_uid):
    # The access history names the namespace as the principal: who gained or lost the table.
    session.add(GrantAudit(
        target_kind="table", target_uid=table_uid, principal_kind="ns", principal_uid=namespace_uid,
        previous_access=previous, new_access=new, actor_user_uid=actor_user_uid,
        reason="namespace_added" if new else "namespace_removed"))


def add_membership(session: Session, *, table_uid: UUID, namespace_uid: UUID, source: str,
                   actor_user_uid: UUID | None = None) -> bool:
    """Put the table in the namespace. A ``declared`` add takes over a ``manual`` row.

    Returns whether anything changed.
    """
    if source not in SOURCES:
        raise ValueError(f"Unknown membership source {source!r}")
    row = session.get(MetaTableNamespace, (table_uid, namespace_uid))
    if row is None:
        session.add(MetaTableNamespace(meta_table_uid=table_uid, namespace_uid=namespace_uid, source=source,
                                       added_by_user_uid=actor_user_uid))
        _audit(session, table_uid, namespace_uid, None, source, actor_user_uid)
    elif row.source == "manual" and source == "declared":
        row.source = "declared"
    else:
        return False
    session.flush()
    return True


def remove_membership(session: Session, *, table_uid: UUID, namespace_uid: UUID,
                      actor_user_uid: UUID | None = None) -> bool:
    row = session.get(MetaTableNamespace, (table_uid, namespace_uid))
    if row is None:
        return False
    _audit(session, table_uid, namespace_uid, row.source, None, actor_user_uid)
    session.delete(row)
    session.flush()
    return True
