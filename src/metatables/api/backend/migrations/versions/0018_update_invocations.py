"""A run of several updaters is one invocation with its own row (ADR 0031).

Revision ID: 0018_update_invocations
Revises: 0017_branch_principals
"""
from uuid import UUID

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string

revision = "0018_update_invocations"
down_revision = "0017_branch_principals"
branch_labels = None
depends_on = None

RUN = sa.table(
    "update_run",
    sa.column("uid", sa.Uuid()), sa.column("update_uid", sa.Uuid()),
    sa.column("started_at", sa.DateTime(timezone=True)), sa.column("ended_at", sa.DateTime(timezone=True)),
    sa.column("error_on_update", sa.Boolean()), sa.column("trace_id", catalog_string(255)),
    sa.column("updated_by_user_uid", sa.Uuid()), sa.column("log_capture", sa.JSON()),
    sa.column("root_run_uid", sa.Uuid()), sa.column("invocation_uid", sa.Uuid()),
)
GRAPH = sa.table(
    "update_run_graph",
    sa.column("root_run_uid", sa.Uuid()), sa.column("snapshot", sa.JSON()), sa.column("node_states", sa.JSON()),
)


def _job_run_uid(log_capture):
    try:
        return UUID(str((log_capture or {}).get("job_run_uid")))
    except (ValueError, AttributeError):
        return None


def upgrade():
    connection = op.get_bind()
    invocation = op.create_table(
        "update_invocation",
        sa.Column("uid", sa.Uuid(), primary_key=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed", sa.Boolean(), nullable=False),
        sa.Column("trace_id", catalog_string(255), nullable=True),
        sa.Column("started_by_user_uid", sa.Uuid(), nullable=True),
        sa.Column("job_run_uid", sa.Uuid(), nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("node_states", sa.JSON(), nullable=False),
    )
    op.create_index("ix_update_invocation_start", "update_invocation", ["started_at"])
    head = op.create_table(
        "update_invocation_head",
        sa.Column("invocation_uid", sa.Uuid(), nullable=False),
        sa.Column("update_uid", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["invocation_uid"], ["update_invocation.uid"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["update_uid"], ["update_node.uid"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("invocation_uid", "update_uid"),
    )
    op.create_index("ix_update_invocation_head_update", "update_invocation_head", ["update_uid", "invocation_uid"])
    # Each saved graph becomes one invocation with one head. It keeps its root run's uid,
    # so every stored root_run_uid already names its invocation.
    invocations, heads = [], []
    for row in connection.execute(
        sa.select(RUN.c.uid, RUN.c.update_uid, RUN.c.started_at, RUN.c.ended_at, RUN.c.error_on_update,
                  RUN.c.trace_id, RUN.c.updated_by_user_uid, RUN.c.log_capture, GRAPH.c.snapshot,
                  GRAPH.c.node_states).join(GRAPH, GRAPH.c.root_run_uid == RUN.c.uid)
    ):
        snapshot = dict(row.snapshot)
        snapshot["head_ids"] = [snapshot.pop("root_id")]
        snapshot["version"] = 2
        invocations.append({
            "uid": row.uid, "started_at": row.started_at, "ended_at": row.ended_at,
            "failed": bool(row.error_on_update), "trace_id": row.trace_id,
            "started_by_user_uid": row.updated_by_user_uid, "job_run_uid": _job_run_uid(row.log_capture),
            "snapshot": snapshot, "node_states": row.node_states,
        })
        heads.append({"invocation_uid": row.uid, "update_uid": row.update_uid})
    if invocations:
        connection.execute(invocation.insert(), invocations)
        connection.execute(head.insert(), heads)
    # A dependency run whose root was deleted has no graph left to point at.
    connection.execute(RUN.update().where(
        RUN.c.root_run_uid.is_not(None),
        RUN.c.root_run_uid.not_in(sa.select(sa.column("uid", sa.Uuid())).select_from(sa.table("update_invocation"))),
    ).values(root_run_uid=None))
    op.drop_index("ix_update_run_root", table_name="update_run")
    # SQLite rebuilds the table; the migration connection has foreign keys off.
    with op.batch_alter_table("update_run") as batch:
        batch.alter_column("root_run_uid", new_column_name="invocation_uid",
                           existing_type=sa.Uuid(), existing_nullable=True)
    with op.batch_alter_table("update_run") as batch:
        batch.create_foreign_key(
            "fk_update_run_invocation_uid", "update_invocation", ["invocation_uid"], ["uid"], ondelete="SET NULL"
        )
    op.create_index("ix_update_run_invocation", "update_run", ["invocation_uid"])
    op.drop_table("update_run_graph")


def downgrade():
    # A graph was keyed by its root run. Only an invocation that carries a run's uid, as
    # every invocation converted by the upgrade does, has a run to be keyed by again.
    connection = op.get_bind()
    graph = op.create_table(
        "update_run_graph",
        sa.Column("root_run_uid", sa.Uuid(), sa.ForeignKey("update_run.uid", ondelete="CASCADE"), primary_key=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("node_states", sa.JSON(), nullable=False),
    )
    invocation = sa.table(
        "update_invocation", sa.column("uid", sa.Uuid()), sa.column("snapshot", sa.JSON()),
        sa.column("node_states", sa.JSON()),
    )
    rows = []
    for row in connection.execute(
        sa.select(invocation.c.uid, invocation.c.snapshot, invocation.c.node_states)
        .join(RUN, RUN.c.uid == invocation.c.uid)
    ):
        snapshot = dict(row.snapshot)
        heads = snapshot.pop("head_ids", [])
        if len(heads) != 1:
            continue
        snapshot["root_id"] = heads[0]
        snapshot["version"] = 1
        rows.append({"root_run_uid": row.uid, "snapshot": snapshot, "node_states": row.node_states})
    if rows:
        connection.execute(graph.insert(), rows)
    connection.execute(RUN.update().where(
        RUN.c.invocation_uid.is_not(None),
        RUN.c.invocation_uid.not_in(sa.select(graph.c.root_run_uid)),
    ).values(invocation_uid=None))
    op.drop_index("ix_update_run_invocation", table_name="update_run")
    with op.batch_alter_table("update_run") as batch:
        batch.drop_constraint("fk_update_run_invocation_uid", type_="foreignkey")
    with op.batch_alter_table("update_run") as batch:
        batch.alter_column("invocation_uid", new_column_name="root_run_uid",
                           existing_type=sa.Uuid(), existing_nullable=True)
    op.create_index("ix_update_run_root", "update_run", ["root_run_uid"])
    op.drop_index("ix_update_invocation_head_update", table_name="update_invocation_head")
    op.drop_table("update_invocation_head")
    op.drop_index("ix_update_invocation_start", table_name="update_invocation")
    op.drop_table("update_invocation")
