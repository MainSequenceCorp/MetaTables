"""Reader/Writer grants, live namespace inheritance and durable grant history.

Revision ID: 0002_security_model
Revises: 0001_initial
"""
from datetime import datetime, timezone
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string, catalog_text

revision = "0002_security_model"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade():
    audit = op.create_table("grant_audit",
        sa.Column("uid", sa.Uuid(), primary_key=True),
        sa.Column("target_kind", catalog_string(16), nullable=False),
        sa.Column("target_uid", sa.Uuid(), nullable=False),
        sa.Column("principal_kind", catalog_string(8), nullable=False),
        sa.Column("principal_uid", sa.Uuid(), nullable=False),
        sa.Column("previous_access", catalog_string(8)),
        sa.Column("new_access", catalog_string(8)),
        sa.Column("actor_user_uid", sa.Uuid()),
        sa.Column("reason", catalog_string(80), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_grant_audit_target", "grant_audit", ["target_kind", "target_uid", "created_at"])
    connection = op.get_bind()
    # Record every retired copy, including copies with no surviving namespace.
    # None is its new *copied* access, not a claim about independent live grants.
    legacy = sa.table("meta_table_inherited_grant", sa.column("uid", sa.Uuid()), sa.column("meta_table_uid", sa.Uuid()),
        sa.column("principal_kind", catalog_string()), sa.column("principal_uid", sa.Uuid()), sa.column("can_edit", sa.Boolean()))
    offset = 0
    while True:
        # Close the read cursor before writing, including on ODBC connections
        # without Multiple Active Result Sets. Keep populated upgrades bounded.
        rows = connection.execute(sa.select(legacy).order_by(legacy.c.uid).limit(1000).offset(offset)).mappings().all()
        if not rows:
            break
        for row in rows:
            connection.execute(audit.insert().values(uid=uuid4(), target_kind="table", target_uid=row["meta_table_uid"],
                principal_kind=row["principal_kind"], principal_uid=row["principal_uid"],
                previous_access="writer" if row["can_edit"] else "reader", new_access=None,
                reason="retired_namespace_copy", created_at=datetime.now(timezone.utc)))
        offset += len(rows)
    op.drop_table("meta_table_inherited_grant")
    op.drop_table("application_team_member")
    op.drop_table("application_team")
    for name, prefix in (("meta_table_grant", "metatable"), ("namespace_grant", "namespace")):
        op.add_column(name, sa.Column("access_level", catalog_string(8), nullable=True))
        op.add_column(name, sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
        grant = sa.table(name, sa.column("can_edit", sa.Boolean()), sa.column("can_view", sa.Boolean()),
            sa.column("access_level", catalog_string(8)), sa.column("updated_at", sa.DateTime(timezone=True)),
            sa.column("created_at", sa.DateTime(timezone=True)))
        connection.execute(grant.update().values(access_level=sa.case((grant.c.can_edit == sa.true(), "writer"), else_="reader"), updated_at=grant.c.created_at))
        # Empty historical flags were never access; retain no false Reader grant.
        connection.execute(grant.delete().where(grant.c.can_view == sa.false()))
        with op.batch_alter_table(name) as batch:
            batch.drop_constraint(f"ck_{prefix}_grant_edit_implies_view", type_="check")
            batch.drop_column("can_view")
            batch.drop_column("can_edit")
            batch.alter_column("access_level", existing_type=catalog_string(8), nullable=False)
            batch.alter_column("updated_at", existing_type=sa.DateTime(timezone=True), nullable=False)
            batch.create_check_constraint(f"ck_{prefix}_grant_access_level", "access_level IN ('reader', 'writer')")


def downgrade():
    raise RuntimeError("Security reconciliation is irreversible; restore a reviewed database backup instead.")
