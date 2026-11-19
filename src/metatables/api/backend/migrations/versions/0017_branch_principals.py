"""A code repository branch can hold roles; bindings record their source (ADR 0029).

Revision ID: 0017_branch_principals
Revises: 0016_table_namespaces
"""
import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string

revision = "0017_branch_principals"
down_revision = "0016_table_namespaces"
branch_labels = None
depends_on = None

GRANTS = (("namespace_grant", "namespace"), ("meta_table_grant", "metatable"))
SOURCES = "source IN ('explicit', 'creator', 'converted', 'declared')"


def upgrade():
    for name, prefix in GRANTS:
        with op.batch_alter_table(name) as batch:
            batch.drop_constraint(f"ck_{prefix}_grant_principal_kind", type_="check")
            # Every existing binding was granted by a person or by registration: explicit.
            batch.add_column(sa.Column("source", catalog_string(16), nullable=False, server_default="explicit"))
        with op.batch_alter_table(name) as batch:
            batch.create_check_constraint(
                f"ck_{prefix}_grant_principal_kind", "principal_kind IN ('user', 'team', 'branch')")
            batch.create_check_constraint(f"ck_{prefix}_grant_source", SOURCES)
    with op.batch_alter_table("sql_principal") as batch:
        batch.add_column(sa.Column("branch_uid", sa.Uuid(), nullable=True))


def downgrade():
    # Branch bindings have no meaning before this revision and are removed.
    connection = op.get_bind()
    with op.batch_alter_table("sql_principal") as batch:
        batch.drop_column("branch_uid")
    for name, _ in GRANTS:
        grant = sa.table(name, sa.column("principal_kind", catalog_string(8)))
        connection.execute(grant.delete().where(grant.c.principal_kind == "branch"))
    for name, prefix in GRANTS:
        with op.batch_alter_table(name) as batch:
            batch.drop_constraint(f"ck_{prefix}_grant_source", type_="check")
            batch.drop_constraint(f"ck_{prefix}_grant_principal_kind", type_="check")
            batch.drop_column("source")
        with op.batch_alter_table(name) as batch:
            batch.create_check_constraint(
                f"ck_{prefix}_grant_principal_kind", "principal_kind IN ('user', 'team')")
