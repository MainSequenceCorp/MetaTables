"""A namespace is a database schema, and a table is in one (ADR 0042).

No table moves: one that exists stays in the schema it is in. Its namespace's name becomes
the name its schema would have, so that what the code declares still finds it.

Revision ID: 0024_namespace_schemas
Revises: 0023_table_concepts
"""
from collections import defaultdict
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string
from metatables.api.backend.backends.contracts import CatalogConfigurationError
from metatables.contracts.namespaces import NamespaceNameError, namespace_name

revision = "0024_namespace_schemas"
down_revision = "0023_table_concepts"
branch_labels = None
depends_on = None

META_TABLE = sa.table("meta_table", sa.column("uid", sa.Uuid()), sa.column("data_source_uid", sa.Uuid()),
                      sa.column("namespace_uid", sa.Uuid()), sa.column("identifier", sa.String()),
                      sa.column("physical_table_name", sa.String()))
NAMESPACE = sa.table("namespace", sa.column("uid", sa.Uuid()), sa.column("name", sa.String()),
                     sa.column("data_source_uid", sa.Uuid()))
MEMBERSHIP = sa.table("meta_table_namespace", sa.column("meta_table_uid", sa.Uuid()),
                      sa.column("namespace_uid", sa.Uuid()))
DATA_SOURCE = sa.table("data_source", sa.column("uid", sa.Uuid()), sa.column("is_runtime", sa.Boolean()))


def _cleaned(name):
    try:
        return namespace_name(name)
    except NamespaceNameError:
        return name  # It keeps its tables, and takes no new ones.


def _plan(connection):
    """Each namespace's new name and DataSource, or a refusal that names what to change."""
    names = {uid: name for uid, name in connection.execute(sa.select(NAMESPACE.c.uid, NAMESPACE.c.name))}
    runtime = connection.scalar(sa.select(DATA_SOURCE.c.uid).where(DATA_SOURCE.c.is_runtime.__eq__(True)))
    members, sources = defaultdict(list), defaultdict(set)
    for table, namespace, source, title in connection.execute(
            sa.select(MEMBERSHIP.c.meta_table_uid, MEMBERSHIP.c.namespace_uid, META_TABLE.c.data_source_uid,
                      sa.func.coalesce(META_TABLE.c.identifier, META_TABLE.c.physical_table_name))
            .join(META_TABLE, META_TABLE.c.uid == MEMBERSHIP.c.meta_table_uid)):
        members[table, title].append(names[namespace])
        sources[namespace].add(source)
    several = [f"{title} ({', '.join(sorted(spaces))})" for (_, title), spaces in members.items() if len(spaces) > 1]
    if several:
        raise CatalogConfigurationError(
            "A table is now in exactly one namespace. Before this upgrade, remove these tables from all but "
            "one of theirs: " + "; ".join(sorted(several)))
    plan, taken = [], {}
    for uid, name in sorted(names.items(), key=lambda item: str(item[0])):
        used = sources[uid]
        source = runtime if runtime is not None and (runtime in used or not used) else min(used, default=None, key=str)
        if source is None:
            raise CatalogConfigurationError(f"Namespace {name!r} has no tables and no runtime DataSource is registered.")
        cleaned = _cleaned(name)
        other = taken.setdefault((source, cleaned), name)
        if other != name:
            raise CatalogConfigurationError(
                f"Namespaces {other!r} and {name!r} would both be schema {cleaned!r}. Before this upgrade, "
                "move the tables of one of them to another namespace.")
        plan.append((uid, cleaned, source))
    return plan


def preflight(connection):
    """Refuse before anything is recorded, so that the previous release still works (ADR 0042)."""
    if sa.inspect(connection).has_table("meta_table_namespace"):
        _plan(connection)


def upgrade():
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    # MySQL repeats an interrupted migration, and the last step removes the memberships.
    plan = _plan(connection) if sa.inspect(connection).has_table("meta_table_namespace") else []
    op.add_column("namespace", sa.Column("data_source_uid", sa.Uuid(), nullable=True))
    op.add_column("namespace", sa.Column("container", catalog_string(8), nullable=False, server_default="none"))
    if sqlite:
        # No batch: one rebuilds the table, and its partial index would be lost.
        op.execute("ALTER TABLE meta_table ADD COLUMN namespace_uid CHAR(32) REFERENCES namespace (uid)")
    else:
        op.add_column("meta_table", sa.Column("namespace_uid", sa.Uuid(), nullable=True))
        op.create_foreign_key("fk_meta_table_namespace", "meta_table", "namespace", ["namespace_uid"], ["uid"])
    op.create_index("ix_metatable_namespace", "meta_table", ["namespace_uid"])
    op.execute(META_TABLE.update().values(namespace_uid=sa.select(MEMBERSHIP.c.namespace_uid).where(
        MEMBERSHIP.c.meta_table_uid == META_TABLE.c.uid).scalar_subquery()))
    with op.batch_alter_table("namespace") as batch:
        batch.drop_constraint("uq_namespace_name", type_="unique")
    for uid, name, source in plan:
        op.execute(NAMESPACE.update().where(NAMESPACE.c.uid == uid).values(name=name, data_source_uid=source))
    with op.batch_alter_table("namespace") as batch:
        batch.alter_column("data_source_uid", existing_type=sa.Uuid(), nullable=False)
        batch.create_unique_constraint("uq_namespace_data_source_name", ["data_source_uid", "name"])
        batch.create_check_constraint(
            "ck_namespace_container", "container IN ('none', 'creating', 'managed', 'external')")
    op.drop_table("meta_table_namespace")


def downgrade():
    connection = op.get_bind()
    membership = op.create_table(
        "meta_table_namespace",
        sa.Column("meta_table_uid", sa.Uuid(), nullable=False),
        sa.Column("namespace_uid", sa.Uuid(), nullable=False),
        sa.Column("source", catalog_string(8), nullable=False),
        sa.Column("added_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("source IN ('declared', 'manual')", name="ck_meta_table_namespace_source"),
        sa.ForeignKeyConstraint(["meta_table_uid"], ["meta_table.uid"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["namespace_uid"], ["namespace.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("meta_table_uid", "namespace_uid"),
    )
    op.create_index(
        "ix_meta_table_namespace_namespace", "meta_table_namespace", ["namespace_uid", "meta_table_uid"])
    rows = [{"meta_table_uid": table, "namespace_uid": namespace, "source": "declared",
             "created_at": datetime.now(timezone.utc)}
            for table, namespace in connection.execute(
                sa.select(META_TABLE.c.uid, META_TABLE.c.namespace_uid).where(META_TABLE.c.namespace_uid.is_not(None)))]
    if rows:
        connection.execute(membership.insert(), rows)
    if connection.dialect.name != "sqlite":
        op.drop_constraint("fk_meta_table_namespace", "meta_table", type_="foreignkey")
    op.drop_index("ix_metatable_namespace", table_name="meta_table")
    with op.batch_alter_table("meta_table") as batch:
        batch.drop_column("namespace_uid")
    with op.batch_alter_table("namespace") as batch:
        batch.drop_constraint("ck_namespace_container", type_="check")
        batch.drop_constraint("uq_namespace_data_source_name", type_="unique")
        batch.create_unique_constraint("uq_namespace_name", ["name"])
        batch.drop_column("container")
        batch.drop_column("data_source_uid")
