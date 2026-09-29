"""SQLAlchemy expression for a parameterized SQL Server single-row upsert."""

import sqlalchemy as sa
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql import ClauseElement, Executable


class Upsert(Executable, ClauseElement):
    inherit_cache = False

    def __init__(self, table, values, keys, updates):
        self.table, self.values, self.keys, self.updates = table, values, keys, updates


@compiles(Upsert, "mssql")
def compile_upsert(element, compiler, **kw):
    quote = compiler.preparer.quote
    target = compiler.process(element.table, asfrom=True, **kw)
    names = tuple(element.values)
    source = sa.select(
        *(
            sa.bindparam(name, element.values[name], type_=element.table.c[name].type).label(name)
            for name in names
        )
    )
    query = compiler.process(source, **kw)
    match = " AND ".join(f"_mt_target.{quote(n)} = _mt_source.{quote(n)}" for n in element.keys)
    updates = ", ".join(f"{quote(n)} = _mt_source.{quote(n)}" for n in element.updates)
    columns = ", ".join(quote(n) for n in names)
    values = ", ".join(f"_mt_source.{quote(n)}" for n in names)
    return (
        f"MERGE INTO {target} WITH (HOLDLOCK) AS _mt_target USING ({query}) AS _mt_source "
        f"ON {match} WHEN MATCHED THEN UPDATE SET {updates} "
        f"WHEN NOT MATCHED THEN INSERT ({columns}) VALUES ({values});"
    )
