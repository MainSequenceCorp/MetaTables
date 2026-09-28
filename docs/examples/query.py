"""Compile bound parameters with explicit catalog permission scope."""
from sqlalchemy import select

from metatables import MetaTable
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement

from .tables import Account


def account_query(table_uid: str, name: str, *, dialect=None):
    statement = select(Account.__table__).where(Account.name == name)
    return compile_sqlalchemy_statement(
        statement, operation="select", dialect=dialect,
        scope_tables=[{"meta_table_uid": table_uid, "access": "read"}],
    )


def find_accounts(table_uid: str, name: str):
    return MetaTable.execute_operation(account_query(table_uid, name))
