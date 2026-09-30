"""Unicode, case-sensitive system identifiers on every hosted engine."""

import sqlalchemy as sa
from sqlalchemy.dialects import mssql, mysql


def catalog_string(length=None):
    return (
        sa.String(length)
        .with_variant(mysql.VARCHAR(length, charset="utf8mb4", collation="utf8mb4_bin"), "mysql")
        .with_variant(mssql.NVARCHAR(length, collation="Latin1_General_100_BIN2"), "mssql")
    )


def catalog_text():
    return (
        sa.Text()
        .with_variant(mysql.TEXT(charset="utf8mb4", collation="utf8mb4_bin"), "mysql")
        .with_variant(mssql.NVARCHAR(None, collation="Latin1_General_100_BIN2"), "mssql")
    )


def credential_text():
    """Encrypted PEM values can exceed MySQL TEXT's 64 KiB capacity."""
    return (sa.Text()
        .with_variant(mysql.LONGTEXT(charset="utf8mb4", collation="utf8mb4_bin"), "mysql")
        .with_variant(mssql.NVARCHAR(None, collation="Latin1_General_100_BIN2"), "mssql"))


def relation_name_type():
    """SQLite's legacy width is descriptive; preserve its schema without a rebuild."""
    return catalog_string(128).with_variant(sa.String(63), "sqlite")
