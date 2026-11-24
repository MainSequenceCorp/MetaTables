"""Rendering rules for the reserved system schema, never application DDL.

The logical constraints are shared. MySQL uses functional unique indexes where
other engines use filtered indexes. SQL Server keeps referential checks and the
catalog unit of work performs cascading changes before deleting parent records,
since this schema has multiple paths to the same parent.
"""

import re

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import CreateIndex

SYSTEM_TABLES = frozenset(
    {
        "application_team",
        "application_team_member",
        "data_source",
        "label",
        "namespace",
        "meta_table",
        "namespace_grant",
        "meta_table_column",
        "meta_table_foreign_key",
        "meta_table_grant",
        "meta_table_index",
        "meta_table_inherited_grant",
        "meta_table_label",
        "physical_operation",
        "time_index_table",
        "update_node",
        "update_dependency",
        "update_details",
        "update_node_label",
        "update_run",
        "update_table_dependency",
        "grant_audit",
        "update_run_graph",
        "update_invocation",
        "update_invocation_head",
    }
)


def system(element):
    return element.table.name in SYSTEM_TABLES and element.table.schema in (None, "dbo", "public")


@compiles(CheckConstraint, "mssql")
def check_mssql(element, compiler, **kw):
    value = compiler.visit_check_constraint(element, **kw)
    if system(element):
        value = re.sub(r"\blength\(", "LEN(", value)
        value = re.sub(r"\btrue\b", "1", value)
        value = re.sub(r"\bfalse\b", "0", value)
        value = value.replace("NOT can_edit OR can_view", "can_edit = 0 OR can_view = 1")
    return value


@compiles(ForeignKeyConstraint, "mssql")
def foreign_key_mssql(element, compiler, **kw):
    value = compiler.visit_foreign_key_constraint(element, **kw)
    if system(element):
        value = value.replace(" ON DELETE CASCADE", "").replace(" ON DELETE SET NULL", "")
    return value


@compiles(CreateIndex, "mysql")
def index_mysql(element, compiler, **kw):
    index = element.element
    if system(index):
        expressions = {
            "uq_source_default": "CASE WHEN is_default = 1 THEN 1 ELSE NULL END",
            "uq_source_runtime": "CASE WHEN is_runtime = 1 THEN 1 ELSE NULL END",
            "uq_metatable_identifier": "NULLIF(identifier, '')",
        }
        if index.name in expressions:
            return "CREATE UNIQUE INDEX %s ON %s ((%s))" % (
                compiler.preparer.quote(index.name),
                compiler.preparer.format_table(index.table),
                expressions[index.name],
            )
    return compiler.visit_create_index(element, **kw)


@compiles(CreateIndex, "mssql")
def index_mssql(element, compiler, **kw):
    index = element.element
    result = compiler.visit_create_index(element, **kw)
    if system(index):
        predicates = {
            "uq_source_default": "is_default = 1",
            "uq_source_runtime": "is_runtime = 1",
            "uq_metatable_identifier": "identifier IS NOT NULL AND identifier <> ''",
            "ix_update_run_admission": "admission_uid IS NOT NULL",
        }
        if index.name in predicates and " WHERE " not in result:
            result += " WHERE " + predicates[index.name]
    return result


# SQL Server's UNIQUE constraint treats NULL as a value. These optional names
# have PostgreSQL/MySQL/SQLite null-distinct semantics, so use filtered indexes.
from sqlalchemy import Table, UniqueConstraint, event

NULLABLE_UNIQUES = {"uq_metatable_fk_name", "uq_metatable_index_name"}


@compiles(UniqueConstraint, "mssql")
def unique_mssql(element, compiler, **kw):
    if system(element) and element.name in NULLABLE_UNIQUES:
        return None
    return compiler.visit_unique_constraint(element, **kw)


@event.listens_for(Table, "after_create")
def nullable_unique_indexes(table, connection, **kwargs):
    if connection.dialect.name != "mssql" or table.name not in SYSTEM_TABLES:
        return
    quote = connection.dialect.identifier_preparer.quote
    qualified = connection.dialect.identifier_preparer.format_table(table)
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint) and constraint.name in NULLABLE_UNIQUES:
            columns = ", ".join(quote(c.name) for c in constraint.columns)
            connection.exec_driver_sql(
                f"CREATE UNIQUE INDEX {quote(constraint.name)} ON {qualified} ({columns}) WHERE [name] IS NOT NULL"
            )
