"""Record who registered each table, now that a namespace Writer gets no creator grant (ADR 0002)."""

import sqlalchemy as sa
from alembic import op

revision = "0012_table_creator"
down_revision = "0011_table_search"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("meta_table") as batch:
        batch.add_column(sa.Column("created_by_user_uid", sa.Uuid(), nullable=True))
    # Until now the creator's own Writer grant was the only record of who registered
    # a table: take the earliest grant a User gave itself on each table.
    audit = sa.table(
        "grant_audit", sa.column("target_kind"), sa.column("target_uid", sa.Uuid()),
        sa.column("principal_kind"), sa.column("principal_uid", sa.Uuid()),
        sa.column("previous_access"), sa.column("new_access"),
        sa.column("actor_user_uid", sa.Uuid()), sa.column("created_at"),
    )
    meta_table = sa.table("meta_table", sa.column("uid", sa.Uuid()), sa.column("created_by_user_uid", sa.Uuid()))
    connection = op.get_bind()
    creators = {}
    for target_uid, actor_uid in connection.execute(
        sa.select(audit.c.target_uid, audit.c.actor_user_uid).where(
            audit.c.target_kind == "table", audit.c.principal_kind == "user",
            audit.c.principal_uid == audit.c.actor_user_uid,
            audit.c.previous_access.is_(None), audit.c.new_access == "writer",
        ).order_by(audit.c.created_at.desc())
    ):
        creators[target_uid] = actor_uid
    for target_uid, actor_uid in creators.items():
        connection.execute(
            meta_table.update().where(meta_table.c.uid == target_uid).values(created_by_user_uid=actor_uid)
        )


def downgrade():
    with op.batch_alter_table("meta_table") as batch:
        batch.drop_column("created_by_user_uid")
