"""What a provider's revisions declare on PostgreSQL, read without a database (MetaTables #135).

SQLite does not record a PostgreSQL schema: JSONB is JSON there and a timestamp has no
time zone. The revisions do record it, so autogenerate on SQLite replays their
``upgrade()`` functions offline, as ``alembic upgrade --sql`` runs them, and keeps the
operations instead of running them. What cannot be followed is forgotten, never guessed.
"""

from __future__ import annotations

import io
import re
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import sqlalchemy as sa
from alembic import context as alembic_context
from alembic import op as alembic_op
from alembic.config import Config
from alembic.operations import BatchOperations, Operations, ops
from alembic.runtime.environment import EnvironmentContext
from alembic.runtime.migration import MigrationContext
from sqlalchemy.dialects import postgresql

from metatables.contracts.namespaces import SQLITE_SEPARATOR, is_default_schema

from .sqlite import unnamed_constraint_name

POSTGRESQL = postgresql.dialect(paramstyle="named")  # named, so a literal % is not doubled

_LITERAL_OR_COMMENT = re.compile(
    r"\b[eE]'(?:\\.|''|[^'\\])*'|'(?:[^']|'')*'|(\$\w*\$).*?\1|--[^\n]*|/\*.*?\*/", re.S
)
_NAME = r'((?:"[^"]+"|[\w$]+)(?:\.(?:"[^"]+"|[\w$]+))*)'
_TABLE_STATEMENT = re.compile(
    r"(?:CREATE|ALTER|DROP)\s+(?:(?:TEMP|TEMPORARY|UNLOGGED)\s+)?TABLE\s+"
    rf"(?:IF\s+(?:NOT\s+)?EXISTS\s+)?(?:ONLY\s+)?{_NAME}\s*(,)?",
    re.I,
)
_TABLE_RENAME = re.compile(rf"\bRENAME\s+TO\s+{_NAME}", re.I)
_COLUMN = r'("[^"]+"|[\w$]+)'
_COLUMN_RENAME = re.compile(rf"\bRENAME\s+(?:COLUMN\s+)?{_COLUMN}\s+TO\s+{_COLUMN}", re.I)
_SCHEMA_MOVE = re.compile(r"\bSET\s+SCHEMA\b", re.I)
_COLUMN_COMMENT = re.compile(rf"COMMENT\s+ON\s+COLUMN\s+{_NAME}", re.I)
_INDEX_STATEMENT = re.compile(r"(?:CREATE\s+(?:UNIQUE\s+)?|ALTER\s+|DROP\s+)INDEX\b", re.I)
# Statements that change rows, access or objects other than tables, never a column's shape.
_NO_SHAPE_CHANGE = re.compile(
    r"(?:INSERT|UPDATE|DELETE|MERGE|SELECT|WITH|VALUES|TRUNCATE|COPY|SET|RESET|SHOW"
    r"|GRANT|REVOKE|ANALYZE|VACUUM|LOCK|REFRESH|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE"
    r"|COMMENT"
    r"|(?:CREATE|ALTER|DROP)\s+(?:OR\s+REPLACE\s+)?(?:EXTENSION|FUNCTION|PROCEDURE|TRIGGER"
    r"|VIEW|MATERIALIZED|POLICY|SEQUENCE|SCHEMA|ROLE)"
    r"|CREATE\s+TYPE|ALTER\s+TYPE\s+\S+\s+ADD\s+VALUE)\b",
    re.I,
)


def schema_key(schema: str | None) -> str | None:
    return None if is_default_schema(schema) else str(schema)


@dataclass(frozen=True)
class TableEvent:
    """What a revision did to a table's identity: renamed it, dropped it, or ``lost`` track.

    ``rename_column`` and ``drop_column`` name the table's ``column``; a renamed table or
    column gets ``new_name``. ``lost`` means the replay cannot tell what the rest of that
    revision did to any table.
    """

    revision: str
    kind: str
    schema: str | None = None
    name: str | None = None
    new_name: str | None = None
    reason: str | None = None
    column: str | None = None


def written_table(written: str) -> tuple[str | None, str]:
    """The schema and name of a table as SQL writes it; unquoted names fold to lower case."""
    schema, _dot, name = written.rpartition(".")

    def unquote(part: str) -> str:
        return part[1:-1] if part.startswith('"') else part.lower()

    return (schema_key(unquote(schema)) if schema else None), unquote(name)


def postgresql_sql(expression: Any) -> str:
    return str(
        expression.compile(
            dialect=POSTGRESQL, compile_kwargs={"literal_binds": True, "include_table": False}
        )
    )


class RevisionHistory:
    """The columns, indexes and named unique constraints at the script heads.

    ``revisions`` replays only those, in that order, and ``downgrade`` runs their
    ``downgrade()`` instead. ``table_events`` keeps every rename and drop of a table and every
    point where the replay lost track, in the order the revisions make them (ADR 0037), and
    every rename and drop of a column.

    ``sqlite_namespaces`` are the provider's own, given when its tables are on SQLite: there
    a revision's SQL has to call ``ledger.account`` ``ledger__account`` (ADR 0042).
    """

    def __init__(self, script: Any, target_metadata: Any = None, config: Any = None, *,
                 revisions: list[Any] | None = None, downgrade: bool = False,
                 sqlite_namespaces: Iterable[str] = ()) -> None:
        self._sqlite_namespaces = tuple(sqlite_namespaces)
        self.table_events: list[TableEvent] = []
        self.created: dict[tuple[str | None, str], str] = {}  # table -> the revision that creates it
        self.schemas: set[str] = set()  # every one that an operation names, of a key's target too
        self.columns: dict[tuple[str | None, str], dict[str, sa.Column]] = {}
        self.indexes: dict[tuple[str | None, str], ops.CreateIndexOp] = {}
        self.uniques: dict[tuple[str | None, str, str], ops.CreateUniqueConstraintOp] = {}
        self.altered_types: dict[tuple[str | None, str, str], Any] = {}
        self.renamed: set[tuple[str | None, str]] = set()
        self._reasons: dict[tuple[str | None, str], str] = {}
        self._reason: str | None = None
        self._revision = ""
        if script is not None:
            self._replay(script, target_metadata, config or Config(), revisions, downgrade)

    def column(self, schema: str | None, table: str, name: str) -> sa.Column | None:
        return self.columns.get((schema_key(schema), table), {}).get(name)

    def index(self, schema: str | None, name: str) -> ops.CreateIndexOp | None:
        return self.indexes.get((schema_key(schema), name))

    def unique(self, schema: str | None, table: str, name: str) -> Any:
        return self.uniques.get((schema_key(schema), table, name))

    def altered_type(self, schema: str | None, table: str, name: str) -> Any:
        """The type a revision gave the column, known even where the rest of it is not."""
        return self.altered_types.get((schema_key(schema), table, name))

    def why_unknown(self, schema: str | None, table: str) -> str:
        return (
            self._reasons.get((schema_key(schema), table.lower()))
            or self._reason
            or "no revision of this provider declares it through Alembic operations"
        )

    def _replay(self, script: Any, target_metadata: Any, config: Any,
                revisions: list[Any] | None = None, downgrade: bool = False) -> None:
        if revisions is None:
            revisions = list(reversed(list(script.walk_revisions())))
        if not revisions:
            return
        options = {"as_sql": True, "output_buffer": io.StringIO()}
        if target_metadata is not None:
            options["target_metadata"] = target_metadata  # for its naming convention
        context = MigrationContext.configure(dialect_name="postgresql", opts=options)
        # Whatever a revision sends directly, through op.get_bind() or the context, is SQL
        # to read; there is no connection to send it on.
        context.impl._exec = lambda construct, *_args, **_kwargs: self._sql(construct)

        operations = Operations(context)
        operations.invoke = lambda operation: self._record(operation, context)

        @contextmanager
        def batch_alter_table(table_name, schema=None, *_args, **_kwargs):
            batch = BatchOperations(
                context, impl=SimpleNamespace(table_name=table_name, schema=schema)
            )
            batch.invoke = operations.invoke
            yield batch

        operations.batch_alter_table = batch_alter_table

        # A revision reaches the database through op or through alembic.context, and during
        # autogenerate both lead to the real one: lend it offline ones, then give them back.
        offline = EnvironmentContext(config, script, as_sql=True)
        offline._migration_context = context
        installed = getattr(alembic_op, "_proxy", None)
        installed_context = getattr(alembic_context, "_proxy", None)
        offline._install_proxy()
        operations._install_proxy()
        try:
            for revision in revisions:
                self._revision = revision.revision
                step = getattr(revision.module, "downgrade" if downgrade else "upgrade", None)
                if step is None:
                    continue
                try:
                    step()
                except Exception as exc:
                    # What it did before or after that point cannot be told.
                    self._forget_everything(
                        f"revision {self._revision} cannot run without a database "
                        f"({type(exc).__name__})"
                    )
        finally:
            operations._remove_proxy()
            offline._remove_proxy()
            if installed is not None:
                installed._install_proxy()
            if installed_context is not None:
                installed_context._install_proxy()

    def _name_schemas(self, operation: Any) -> None:
        named = {getattr(operation, "schema", None)}
        keys = []
        if isinstance(operation, ops.CreateForeignKeyOp):
            named |= {operation.kw.get("source_schema"), operation.kw.get("referent_schema")}
        elif isinstance(operation, ops.AddColumnOp):
            keys = operation.column.foreign_keys
        elif isinstance(operation, ops.CreateTableOp):
            for item in operation.columns:
                keys += getattr(item, "elements" if isinstance(item, sa.ForeignKeyConstraint) else "foreign_keys", ())
        named |= {key.target_fullname.rpartition(".")[0].rpartition(".")[0] for key in keys}
        self.schemas |= {str(schema) for schema in named if not is_default_schema(schema)}

    def _record(self, operation: Any, context: MigrationContext) -> Any:
        self._name_schemas(operation)
        schema = schema_key(getattr(operation, "schema", None))
        if isinstance(operation, ops.CreateTableOp):
            table = operation.to_table(context)
            if operation.if_not_exists and (schema, table.name) in self.columns:
                return table
            self._drop_table(schema, table.name)
            self._declare(schema, table)
            self.created[(schema, table.name)] = self._revision
            return table  # a revision may insert into what create_table returns
        if isinstance(operation, ops.AddColumnOp):
            if operation.if_not_exists and self.column(
                schema, operation.table_name, operation.column.name
            ) is not None:
                return None
            table = ops.CreateTableOp(
                operation.table_name, [operation.column], schema=operation.schema
            ).to_table(context)
            self._declare(schema, table)
        elif isinstance(operation, ops.DropTableOp):
            self._event("drop", schema, operation.table_name)
            self._drop_table(schema, operation.table_name)
        elif isinstance(operation, ops.RenameTableOp):
            self._event("rename", schema, operation.table_name, operation.new_table_name)
            self._rename_table(schema, operation.table_name, operation.new_table_name)
        elif isinstance(operation, ops.DropColumnOp):
            self._event("drop_column", schema, operation.table_name,
                        column=str(operation.column_name))
            self.columns.get((schema, operation.table_name), {}).pop(operation.column_name, None)
            self.altered_types.pop((schema, operation.table_name, operation.column_name), None)
        elif isinstance(operation, ops.AlterColumnOp):
            self._alter_column(schema, operation)
        elif isinstance(operation, ops.CreateIndexOp):
            if not (operation.if_not_exists and self.index(schema, str(operation.index_name))):
                self._declare_index(schema, operation)
        elif isinstance(operation, ops.DropIndexOp):
            self.indexes.pop((schema, str(operation.index_name)), None)
        elif isinstance(operation, ops.CreateUniqueConstraintOp):
            constraint = operation.to_constraint(context)  # applies its naming convention
            name = constraint.name
            if not isinstance(name, str):
                name = unnamed_constraint_name(constraint)
            self.uniques[(schema, operation.table_name, str(name))] = operation
        elif isinstance(operation, ops.DropConstraintOp):
            self.uniques.pop((schema, operation.table_name, str(operation.constraint_name)), None)
        elif isinstance(operation, ops.ExecuteSQLOp):
            self._sql(operation.sqltext)
        elif not isinstance(
            operation,
            (
                ops.AddConstraintOp,
                ops.BulkInsertOp,
                ops.CreateTableCommentOp,
                ops.DropTableCommentOp,
            ),
        ):
            self._forget_everything(
                f"revision {self._revision} uses {type(operation).__name__}, which is not followed"
            )
        return None

    def _declare(self, schema: str | None, table: sa.Table) -> None:
        columns = self.columns.setdefault((schema, table.name), {})
        for column in table.columns:
            columns[column.name] = column._copy()
        for index in table.indexes:
            self._declare_index(schema, ops.CreateIndexOp.from_index(index))
        for constraint in table.constraints:
            if isinstance(constraint, sa.UniqueConstraint):
                name = constraint.name
                if not isinstance(name, str):
                    name = unnamed_constraint_name(constraint)
                self.uniques[(schema, table.name, str(name))] = (
                    ops.CreateUniqueConstraintOp.from_constraint(constraint)
                )

    def _declare_index(self, schema: str | None, operation: ops.CreateIndexOp) -> None:
        columns = []
        for column in operation.columns:
            if isinstance(column, str):
                columns.append(column)
            elif isinstance(column, sa.Column):
                columns.append(column.name)
            else:
                columns.append(sa.literal_column(postgresql_sql(column)))
        self.indexes[(schema, str(operation.index_name))] = ops.CreateIndexOp(
            operation.index_name,
            operation.table_name,
            columns,
            schema=operation.schema,
            unique=operation.unique,
            **operation.kw,
        )

    def _alter_column(self, schema: str | None, operation: ops.AlterColumnOp) -> None:
        if operation.modify_name and operation.modify_name != operation.column_name:
            self._event("rename_column", schema, operation.table_name, str(operation.modify_name),
                        column=str(operation.column_name))
            self._rename_indexed_column(schema, operation)
        table, new_name = operation.table_name, operation.modify_name or operation.column_name
        altered = self.altered_types.pop((schema, table, str(operation.column_name)), None)
        if operation.modify_type is not None:
            altered = sa.types.to_instance(operation.modify_type)
        if altered is not None:
            self.altered_types[(schema, table, str(new_name))] = altered
        columns = self.columns.get((schema, operation.table_name), {})
        column = columns.pop(operation.column_name, None)
        if column is None:
            return
        column = column._copy()
        if operation.modify_type is not None:
            column.type = sa.types.to_instance(operation.modify_type)
        if operation.modify_nullable is not None:
            column.nullable = operation.modify_nullable
        if operation.modify_comment is not False:
            column.comment = operation.modify_comment
        if operation.modify_server_default is not False:
            default = operation.modify_server_default
            column.server_default = sa.Column(
                "value", sa.Integer, server_default=default
            ).server_default
        name = str(operation.modify_name or operation.column_name)
        column.name = column.key = name
        columns[name] = column

    def _rename_indexed_column(self, schema: str | None, operation: ops.AlterColumnOp) -> None:
        old, new = str(operation.column_name), str(operation.modify_name)
        self.renamed.add((schema, operation.table_name))
        for key, index in list(self.indexes.items()):
            if key[0] != schema or index.table_name != operation.table_name:
                continue
            # A name inside an expression or an option is SQL this does not rewrite.
            if set(index.kw) - {"postgresql_using"} or not all(
                isinstance(column, str) for column in index.columns
            ):
                del self.indexes[key]
                self._reasons[(schema, operation.table_name.lower())] = (
                    f"revision {self._revision} renames a column of its table"
                )
            else:
                index.columns = [new if column == old else column for column in index.columns]

    def _rename_table(self, schema: str | None, old: str, new: str) -> None:
        self.renamed.add((schema, new))
        for key in [key for key in self.altered_types if key[:2] == (schema, old)]:
            self.altered_types[(schema, new, key[2])] = self.altered_types.pop(key)
        if (schema, old) in self.columns:
            self.columns[(schema, new)] = self.columns.pop((schema, old))
        for (index_schema, _name), index in self.indexes.items():
            if index_schema == schema and index.table_name == old:
                index.table_name = new
        for key in [key for key in self.uniques if key[:2] == (schema, old)]:
            self.uniques[(schema, new, key[2])] = self.uniques.pop(key)

    def _drop_table(self, schema: str | None, name: str) -> None:
        self.columns.pop((schema, name), None)
        for key in [key for key in self.altered_types if key[:2] == (schema, name)]:
            del self.altered_types[key]
        for key, index in list(self.indexes.items()):
            if key[0] == schema and index.table_name == name:
                del self.indexes[key]
        for key in [key for key in self.uniques if key[:2] == (schema, name)]:
            del self.uniques[key]

    def _sql(self, construct: Any) -> None:
        """Follow raw SQL only far enough to know what it makes unknown."""
        try:
            sql = (
                construct
                if isinstance(construct, str)
                else str(construct.compile(dialect=POSTGRESQL))
            )
        except Exception as exc:
            self._forget_everything(
                f"revision {self._revision} runs SQL that cannot be read ({type(exc).__name__})"
            )
            return
        sql = _LITERAL_OR_COMMENT.sub(lambda m: " " if m[0][:2] in ("--", "/*") else "''", sql)
        for statement in filter(None, (part.strip() for part in sql.split(";"))):
            reason = f"revision {self._revision} changes it with SQL"
            if table := _TABLE_STATEMENT.match(statement):
                if table[2]:  # DROP TABLE one, another
                    self._forget_everything(reason)
                    continue
                schema, name = self._written_table(table[1])
                self._forget_table(schema, name, reason)
                if statement[:4].upper() == "DROP":
                    self._event("drop", schema, name)
                elif renamed := _TABLE_RENAME.search(statement):
                    new_schema, new = self._written_table(renamed[1])
                    self._forget_table(new_schema or schema, new, reason)
                    if new_schema in (None, schema):  # PostgreSQL writes it without its schema
                        self._event("rename", schema, name, new)
                    else:
                        self._lose(f"revision {self._revision} moves {name} to {new_schema} with SQL")
                elif renamed := _COLUMN_RENAME.search(statement):
                    self._event("rename_column", schema, name, written_table(renamed[2])[1],
                                column=written_table(renamed[1])[1])
                elif _SCHEMA_MOVE.search(statement):
                    self._lose(f"revision {self._revision} moves {name} to another schema with SQL")
            elif column := _COLUMN_COMMENT.match(statement):
                self._forget_table(*self._written_table(column[1].rpartition(".")[0]), reason)
            elif _INDEX_STATEMENT.match(statement):
                self.indexes.clear()
                self._reason = f"revision {self._revision} changes indexes with SQL"
            elif not _NO_SHAPE_CHANGE.match(statement):
                self._forget_everything(
                    f"revision {self._revision} runs SQL that is not followed "
                    f"({' '.join(statement.split()[:2])})"
                )

    def _written_table(self, written: str) -> tuple[str | None, str]:
        schema, name = written_table(written)
        namespace, separator, table = name.partition(SQLITE_SEPARATOR)
        if schema is None and separator and table and namespace in self._sqlite_namespaces:
            return namespace, table
        return schema, name

    def _forget_table(self, schema: str | None, name: str, reason: str) -> None:
        name = name.lower()
        self._reasons[(schema, name)] = reason
        for key in list(self.columns):
            if key[0] == schema and key[1].lower() == name:
                self._drop_table(*key)
        for key, index in list(self.indexes.items()):
            if key[0] == schema and index.table_name.lower() == name:
                del self.indexes[key]
        for known in (self.uniques, self.altered_types):
            for key in [key for key in known if key[0] == schema and key[1].lower() == name]:
                del known[key]

    def _event(self, kind: str, schema: str | None, name: str, new_name: str | None = None, *,
               column: str | None = None) -> None:
        self.table_events.append(
            TableEvent(self._revision, kind, schema_key(schema), name, new_name, column=column))

    def _lose(self, reason: str) -> None:
        self.table_events.append(TableEvent(self._revision, "lost", reason=reason))

    def _forget_everything(self, reason: str) -> None:
        self._lose(reason)
        self.columns.clear()
        self.indexes.clear()
        self.uniques.clear()
        self.altered_types.clear()
        self._reasons.clear()
        self._reason = reason
