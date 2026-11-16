"""A table can be in several namespaces (ADR 0028).

Revision ID: 0016_table_namespaces
Revises: 0015_namespace_creator
"""
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string

revision = "0016_table_namespaces"
down_revision = "0015_namespace_creator"
branch_labels = None
depends_on = None


def _drop_namespace_foreign_key():
    # 0001 created the key without a name, so each engine chose its own. SQLite cannot
    # alter constraints; its table rebuild below leaves the key out with the column.
    if op.get_bind().dialect.name == "sqlite":
        return
    for key in sa.inspect(op.get_bind()).get_foreign_keys("meta_table"):
        if key["constrained_columns"] == ["namespace_uid"] and key.get("name"):
            op.drop_constraint(key["name"], "meta_table", type_="foreignkey")


def upgrade():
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
        "ix_meta_table_namespace_namespace", "meta_table_namespace", ["namespace_uid", "meta_table_uid"]
    )
    # Every existing link becomes one declared membership, so no access changes.
    meta_table = sa.table("meta_table", sa.column("uid", sa.Uuid()), sa.column("namespace_uid", sa.Uuid()))
    now = datetime.now(timezone.utc)
    rows = [
        {"meta_table_uid": table_uid, "namespace_uid": namespace_uid, "source": "declared", "created_at": now}
        for table_uid, namespace_uid in connection.execute(
            sa.select(meta_table.c.uid, meta_table.c.namespace_uid).where(meta_table.c.namespace_uid.is_not(None))
        )
    ]
    if rows:
        connection.execute(membership.insert(), rows)
    _drop_namespace_foreign_key()
    op.drop_index("ix_metatable_namespace", table_name="meta_table")
    # SQLite rebuilds the table; the migration connection has foreign keys off.
    with op.batch_alter_table("meta_table") as batch:
        batch.drop_column("namespace_uid")


def downgrade():
    # A table goes back to one namespace: the first by name of those it is in.
    connection = op.get_bind()
    with op.batch_alter_table("meta_table") as batch:
        batch.add_column(sa.Column("namespace_uid", sa.Uuid(), nullable=True))
        batch.create_foreign_key(
            "fk_meta_table_namespace_uid", "namespace", ["namespace_uid"], ["uid"], ondelete="SET NULL"
        )
    op.create_index("ix_metatable_namespace", "meta_table", ["namespace_uid"], unique=False)
    meta_table = sa.table("meta_table", sa.column("uid", sa.Uuid()), sa.column("namespace_uid", sa.Uuid()))
    membership = sa.table(
        "meta_table_namespace", sa.column("meta_table_uid", sa.Uuid()), sa.column("namespace_uid", sa.Uuid())
    )
    namespace = sa.table("namespace", sa.column("uid", sa.Uuid()), sa.column("name"))
    first = {}
    for table_uid, namespace_uid in connection.execute(
        sa.select(membership.c.meta_table_uid, membership.c.namespace_uid)
        .join(namespace, namespace.c.uid == membership.c.namespace_uid)
        .order_by(namespace.c.name.desc())
    ):
        first[table_uid] = namespace_uid
    for table_uid, namespace_uid in first.items():
        connection.execute(
            meta_table.update().where(meta_table.c.uid == table_uid).values(namespace_uid=namespace_uid)
        )
    op.drop_index("ix_meta_table_namespace_namespace", table_name="meta_table_namespace")
    op.drop_table("meta_table_namespace")
