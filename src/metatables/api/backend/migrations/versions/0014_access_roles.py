"""Reader/Writer grants become roles; admins get a database role (ADR 0024).

Revision ID: 0014_access_roles
Revises: 0013_security_check
"""
import sqlalchemy as sa
from alembic import op

from metatables.api.backend.backends.catalog_types import catalog_string

revision = "0014_access_roles"
down_revision = "0013_security_check"
branch_labels = None
depends_on = None

ROLES = "access_level IN ('metadata_viewer', 'data_viewer', 'data_writer', 'editor', 'owner')"
# Table Writers could share their table, so they become owners. A workload User
# never uses owner's access management (ADR 0024 constraints), so the conversion
# needs no platform lookup. Namespace Writers could only register tables: editor.
CONVERSIONS = (("meta_table_grant", "metatable", "owner"), ("namespace_grant", "namespace", "editor"))


def upgrade():
    connection = op.get_bind()
    for name, prefix, writer in CONVERSIONS:
        with op.batch_alter_table(name) as batch:
            batch.drop_constraint(f"ck_{prefix}_grant_access_level", type_="check")
            batch.alter_column("access_level", existing_type=catalog_string(8), type_=catalog_string(16),
                               existing_nullable=False)
        grant = sa.table(name, sa.column("access_level", catalog_string(16)))
        connection.execute(grant.update().values(access_level=sa.case(
            (grant.c.access_level == "writer", writer), else_="data_viewer")))
        with op.batch_alter_table(name) as batch:
            batch.create_check_constraint(f"ck_{prefix}_grant_access_level", ROLES)
    with op.batch_alter_table("grant_audit") as batch:
        for column in ("previous_access", "new_access"):
            batch.alter_column(column, existing_type=catalog_string(8), type_=catalog_string(16),
                               existing_nullable=True)
    with op.batch_alter_table("sql_principal") as batch:
        batch.add_column(sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    # Roles that write become Writer again, the others Reader; metadata_viewer gains reads.
    connection = op.get_bind()
    with op.batch_alter_table("sql_principal") as batch:
        batch.drop_column("is_admin")
    for name, prefix, _writer in CONVERSIONS:
        with op.batch_alter_table(name) as batch:
            batch.drop_constraint(f"ck_{prefix}_grant_access_level", type_="check")
        grant = sa.table(name, sa.column("access_level", catalog_string(16)))
        connection.execute(grant.update().values(access_level=sa.case(
            (grant.c.access_level.in_(("data_writer", "editor", "owner")), "writer"), else_="reader")))
        with op.batch_alter_table(name) as batch:
            batch.alter_column("access_level", existing_type=catalog_string(16), type_=catalog_string(8),
                               existing_nullable=False)
            batch.create_check_constraint(f"ck_{prefix}_grant_access_level", "access_level IN ('reader', 'writer')")
