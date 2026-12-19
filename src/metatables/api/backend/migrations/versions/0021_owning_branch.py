"""A namespace can be owned by a code repository branch (ADR 0029, #182).

Bindings gain the source ``owning``: the branch that owns a namespace, whose workloads
hold ``editor`` on it. Which branch owns an existing namespace is read from the platform
by the deployment after this revision, not here.

Revision ID: 0021_owning_branch
Revises: 0020_run_trace_ids
"""
import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string

revision = "0021_owning_branch"
down_revision = "0020_run_trace_ids"
branch_labels = None
depends_on = None

GRANTS = (("namespace_grant", "namespace"), ("meta_table_grant", "metatable"))
BEFORE = "source IN ('explicit', 'creator', 'converted', 'declared')"
AFTER = "source IN ('explicit', 'creator', 'converted', 'declared', 'owning')"


def upgrade():
    for name, prefix in GRANTS:
        with op.batch_alter_table(name) as batch:
            batch.drop_constraint(f"ck_{prefix}_grant_source", type_="check")
        with op.batch_alter_table(name) as batch:
            batch.create_check_constraint(f"ck_{prefix}_grant_source", AFTER)


def downgrade():
    # An owning binding has no meaning before this revision; it becomes an explicit one.
    connection = op.get_bind()
    for name, prefix in GRANTS:
        grant = sa.table(name, sa.column("source", catalog_string(16)))
        connection.execute(grant.update().where(grant.c.source == "owning").values(source="explicit"))
        with op.batch_alter_table(name) as batch:
            batch.drop_constraint(f"ck_{prefix}_grant_source", type_="check")
        with op.batch_alter_table(name) as batch:
            batch.create_check_constraint(f"ck_{prefix}_grant_source", BEFORE)
