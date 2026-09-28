"""Admit MySQL and SQL Server connection registrations."""

from alembic import op
import sqlalchemy as sa

revision = "0013_database_source_engines"
down_revision = "0012_data_source_registry"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("data_source") as batch:
        batch.drop_constraint("ck_source_engine", type_="check")
        batch.create_check_constraint("ck_source_engine", "class_type IN ('sqlite', 'postgresql', 'timescale_db', 'mysql', 'mssql')")


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM data_source WHERE class_type IN ('mysql', 'mssql')")):
        raise RuntimeError("Remove MySQL and MSSQL registrations before downgrading the catalog.")
    with op.batch_alter_table("data_source") as batch:
        batch.drop_constraint("ck_source_engine", type_="check")
        batch.create_check_constraint("ck_source_engine", "class_type IN ('sqlite', 'postgresql', 'timescale_db')")
