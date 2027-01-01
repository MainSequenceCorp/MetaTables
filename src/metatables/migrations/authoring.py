"""Author on SQLite the revision PostgreSQL needs (MetaTables #135).

- An expression is written for each of the two dialects where they differ.
- The previous state, which a downgrade restores and a comparison starts from, is what
  the revisions declare (``history``), not SQLite's reflection of it.
- Where that cannot be known, the downgrade refuses on other dialects; it never guesses.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import sqlalchemy as sa
from alembic import util
from alembic.autogenerate import renderers
from alembic.ddl.postgresql import PostgresqlImpl
from alembic.ddl.sqlite import SQLiteImpl
from alembic.operations import ops
from alembic.util.sqla_compat import is_expression_index
from sqlalchemy.dialects import sqlite
from sqlalchemy.exc import CompileError

from metatables.contracts.namespaces import qualified_name

from .history import POSTGRESQL, RevisionHistory, schema_key
from .sqlite import unnamed_constraint_name
from .table_definition import escaped, verbatim

_POSTGRESQL = PostgresqlImpl(POSTGRESQL, None, False, None, None, {})
_SQLITE = SQLiteImpl(sqlite.dialect(), None, False, None, None, {})


class _SQLPerDialect(str):
    """SQL whose ``repr``, which Alembic writes into a revision, chooses by dialect."""

    def __new__(cls, on_postgresql: str, on_sqlite: str, prefix: str):
        sql = super().__new__(cls, on_postgresql)
        sql.on_sqlite, sql.prefix = on_sqlite, prefix
        return sql

    def __repr__(self) -> str:
        return (
            f"{self.on_sqlite!r} if {self.prefix}get_context().dialect.name == 'sqlite' "
            f"else {str(self)!r}"
        )


class _DeclaredSQL(sa.TextClause):
    """Reflected SQL that also carries what the revisions declare for PostgreSQL.

    Comparisons read ``text``, SQLite's own. Only rendering uses the declared SQL.
    """

    inherit_cache = True

    def __init__(self, on_sqlite: str, on_postgresql: str) -> None:
        super().__init__(on_sqlite)
        self.on_sqlite, self.on_postgresql = on_sqlite, on_postgresql


def render_for_both_dialects(migration_context: Any) -> None:
    """Make this context write PostgreSQL's SQL, and SQLite's where that differs."""
    impl = migration_context.impl
    native = impl.render_ddl_sql_expr
    prefix = migration_context.opts.get("alembic_module_prefix") or "op."

    def compiled(dialect_impl, expression, **options):
        try:
            return dialect_impl.render_ddl_sql_expr(expression, **options)
        except CompileError:
            return None

    def render(expression, **options):
        # An index's expression is written as literal_column(), everything else as text().
        written = str if options.get("is_index") else escaped
        expression = verbatim(expression)
        if isinstance(expression, _DeclaredSQL):
            on_postgresql, on_sqlite = expression.on_postgresql, expression.on_sqlite
        else:
            on_postgresql = compiled(_POSTGRESQL, expression, **options)
            if on_postgresql is None:
                return written(native(expression, **options))
            on_sqlite = compiled(_SQLITE, expression, **options)
            # No SQLite form, or one that kept a placeholder (IS DISTINCT FROM): SQLite
            # runs PostgreSQL's or has none.
            if on_sqlite is None or ("?" in on_sqlite and "?" not in on_postgresql):
                return written(on_postgresql)
        if on_sqlite == f"({on_postgresql})":
            return written(on_sqlite)  # SQLite needs the parentheses and PostgreSQL accepts them
        if on_sqlite == on_postgresql or on_postgresql == f"({on_sqlite})":
            return written(on_postgresql)
        return _SQLPerDialect(written(on_postgresql), written(on_sqlite), prefix)

    impl.render_ddl_sql_expr = render


def _listed(unknown: dict[str, str], limit: int | None = None) -> str:
    """The names under each reason they are unknown for."""
    by_reason: dict[str, list[str]] = {}
    for name, reason in unknown.items():
        by_reason.setdefault(reason, []).append(name)
    parts = []
    for reason, names in by_reason.items():
        more = f" and {len(names) - limit} more" if limit and len(names) > limit else ""
        parts.append(f"{', '.join(names[:limit])}{more} ({reason})")
    return "; ".join(parts)


class UnknownPreviousStateOp(ops.MigrateOperation):
    """The first line of a downgrade whose previous state no revision tells."""

    def __init__(self, unknown: dict[str, str]) -> None:
        self.unknown = unknown

    def to_diff_tuple(self) -> tuple[str, dict[str, str]]:
        return ("unknown_previous_state", self.unknown)


@renderers.dispatch_for(UnknownPreviousStateOp)
def _render_unknown_previous_state(autogen_context, operation) -> list[str]:
    prefix = autogen_context.opts.get("alembic_module_prefix") or "op."
    message = (
        f"The previous definition of {_listed(operation.unknown)} is unknown. This revision "
        "was authored on SQLite, which does not record it. Write it in the operations "
        "below, then remove this check."
    )
    return [
        f"if {prefix}get_context().dialect.name != 'sqlite':",
        f"raise NotImplementedError({message!r})",
        "",  # ends the if
    ]


class SQLiteAuthoring:
    """Stand in, during autogenerate on SQLite, for what its reflection cannot tell."""

    def __init__(self, migration_context: Any, target_metadata: Any) -> None:
        self.autogenerating = False
        self._context = migration_context
        self._target_metadata = target_metadata
        self._history: RevisionHistory | None = None
        # By schema and table: namespaces may have tables of the same name (ADR 0042).
        self._uncertain_defaults: set[tuple[str | None, str, str]] = set()
        self._not_comparable: dict[str, str] = {}
        self._taken: dict[tuple[str | None, str], set[str]] = {}
        reflect = migration_context.impl.autogen_column_reflect

        def column_reflect(inspector, table, column):
            reflect(inspector, table, column)
            # A batch rebuild at upgrade reflects too, and there SQLite's view is right.
            if self.autogenerating:
                self._declare(table, column)

        migration_context.impl.autogen_column_reflect = column_reflect
        correct = migration_context.impl.correct_for_autogen_constraints

        def correct_constraints(conn_uniques, conn_indexes, model_uniques, model_indexes):
            # PostgreSQL names every constraint; unnamed, a removed one cannot even be seen.
            self._name_reflected(conn_uniques)
            # Alembic leaves every expression index out, as SQLite cannot compare one. It does
            # know each index's name, so one it lacks and no revision declares is still created.
            created = {
                index
                for index in model_indexes
                if index.name and is_expression_index(index) and self._is_new_index(index)
            }
            model_indexes.difference_update(created)
            correct(conn_uniques, conn_indexes, model_uniques, model_indexes)
            model_indexes.update(created)

        migration_context.impl.correct_for_autogen_constraints = correct_constraints
        correct_keys = migration_context.impl.correct_for_autogen_foreignkeys

        def correct_foreign_keys(conn_keys, model_keys):
            self._name_reflected(conn_keys)
            correct_keys(conn_keys, model_keys)

        migration_context.impl.correct_for_autogen_foreignkeys = correct_foreign_keys

    @property
    def history(self) -> RevisionHistory:
        if self._history is None:
            connection = self._context.connection
            # The replay is offline; this holds for a connection a revision kept, too.
            connection.exec_driver_sql("PRAGMA query_only = ON")
            try:
                self._history = RevisionHistory(
                    self._context.script, self._target_metadata, self._context.config,
                    sqlite_namespaces=getattr(connection.dialect, "namespaces", ()),
                )
            finally:
                connection.exec_driver_sql("PRAGMA query_only = OFF")
        return self._history

    def start_autogenerating(self) -> None:
        """Called before Alembic reads any table. The database may still have a key to a
        namespace that no model names any more; the revisions do name it."""
        self.autogenerating = True
        self._context.connection.dialect.namespaces |= self.history.schemas

    def _declare(self, table: sa.Table, column: dict[str, Any]) -> None:
        declared = self.history.column(table.schema, table.name, column["name"])
        if declared is None:
            return
        column["type"] = _type_for_both(declared.type, column["type"])
        if declared.comment:
            column["comment"] = declared.comment
        default, reflected = declared.server_default, column.get("default")
        if isinstance(default, sa.Identity):
            column["default"] = default._copy()
        elif isinstance(default, sa.Computed) and "computed" in column:
            on_sqlite = column.pop("computed")["sqltext"]
            on_postgresql = _POSTGRESQL.render_ddl_sql_expr(default.sqltext)
            column["default"] = sa.Computed(
                _DeclaredSQL(on_sqlite, on_postgresql), persisted=default.persisted
            )
        elif isinstance(default, sa.DefaultClause) and reflected is not None:
            compiler = POSTGRESQL.ddl_compiler(POSTGRESQL, None)
            on_postgresql = compiler.get_column_default_string(
                sa.Column("value", sa.Integer, server_default=default.arg)
            )
            column["default"] = _DeclaredSQL(str(reflected), on_postgresql)
        elif (default is None) != (reflected is None):
            self._uncertain_defaults.add((schema_key(table.schema), table.name, column["name"]))

    def _name_reflected(self, constraints: set[Any]) -> None:
        named = {str(item.name) for item in constraints if isinstance(item.name, str)}
        unnamed = [item for item in constraints if not isinstance(item.name, str)]
        defaults = Counter(unnamed_constraint_name(item) for item in unnamed)
        for constraint in constraints:
            self._taken.setdefault(_key(constraint.table), set()).update(named, defaults)
        for constraint in unnamed:
            name = unnamed_constraint_name(constraint)
            if defaults[name] == 1 and name not in named:  # else which one it is cannot be told
                constraint.name = name

    def _is_new_index(self, index: sa.Index) -> bool:
        found = self._context.connection.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (str(index.name),)
        ).first()
        return found is None and self.history.index(index.table.schema, str(index.name)) is None

    def compare_type(self, inspected: sa.Column, model: sa.Column, model_type: Any) -> bool | None:
        """True for a change PostgreSQL would show; None leaves the decision to Alembic."""
        schema, table = inspected.table.schema, inspected.table.name
        declared = self.history.column(schema, table, inspected.name)
        if declared is None:
            if _is_integer_key(inspected) and _is_integer(model_type):
                altered = self.history.altered_type(schema, table, inspected.name)
                if altered is not None and _is_integer(altered):
                    if altered.compile(POSTGRESQL) == model_type.compile(POSTGRESQL):
                        return False  # a revision already changed it
            try:
                on_sqlite = inspected.type.compile(dialect=_SQLITE.dialect).upper()
                # SQLite cannot show a change between types it stores alike: to or from JSONB,
                # a time zone, UUID.
                hidden = on_sqlite in ("JSON", "FLOAT") or (
                    model_type.compile(dialect=POSTGRESQL).upper() != on_sqlite
                )
            except CompileError:
                hidden = True
            if hidden:
                self._not_comparable[f"{qualified_name(schema, table)}.{inspected.name}"] = (
                    self.history.why_unknown(schema, table))
            return None
        try:
            changed = _POSTGRESQL.compare_type(
                sa.Column(inspected.name, declared.type), sa.Column(model.name, model_type)
            )
        except CompileError:
            return None
        if changed:
            return True
        return False if _is_integer_key(inspected) and _is_integer(declared.type) else None

    def restore_previous_state(self, script: ops.MigrationScript) -> None:
        if self._not_comparable:
            util.warn(
                f"Autogenerate on SQLite cannot compare the PostgreSQL type of "
                f"{_listed(self._not_comparable, 5)}. Write a change of such a type by hand, "
                "or author it on PostgreSQL."
            )
        for upgrade, downgrade in zip(script.upgrade_ops_list, script.downgrade_ops_list):
            ambiguous = self._ambiguous_names(upgrade)
            self._name_constraints(upgrade, ambiguous)
            self._name_constraints(downgrade, ambiguous)
        for downgrade in script.downgrade_ops_list:
            unknown: dict[str, str] = {}
            self._restore(downgrade, unknown)
            if unknown:
                downgrade.ops.insert(0, UnknownPreviousStateOp(unknown))
                util.warn(
                    f"SQLite does not record the PostgreSQL definition of {_listed(unknown, 5)}. "
                    "The generated downgrade refuses on other dialects until it is written; "
                    "autogenerate that revision on PostgreSQL to get it written for you."
                )

    def _ambiguous_names(self, upgrade: ops.OpContainer) -> set[tuple[Any, str]]:
        """Default names, with their tables, that would not mean one constraint after this upgrade."""
        created: Counter[tuple[Any, str]] = Counter()
        freed: set[tuple[Any, str]] = set()
        containers = [upgrade]
        while containers:
            for operation in containers.pop().ops:
                if isinstance(operation, ops.OpContainer):
                    containers.append(operation)
                elif isinstance(operation, ops.DropConstraintOp) and operation.constraint_name:
                    table = schema_key(operation.schema), operation.table_name
                    freed.add((table, str(operation.constraint_name)))
                elif isinstance(
                    operation, (ops.CreateForeignKeyOp, ops.CreateUniqueConstraintOp)
                ) and not isinstance(operation.constraint_name, str):
                    constraint = operation.to_constraint()
                    created[(_key(constraint.table), unnamed_constraint_name(constraint))] += 1
        taken = {(table, name) for table, names in self._taken.items() for name in names} - freed
        return {key for key, count in created.items() if count > 1} | taken

    def _name_constraints(
        self, container: ops.OpContainer, ambiguous: set[tuple[Any, str]]
    ) -> None:
        dropped = {op.column_name for op in container.ops if isinstance(op, ops.DropColumnOp)}
        for operation in list(container.ops):
            if isinstance(operation, ops.OpContainer):
                self._name_constraints(operation, ambiguous)
                continue
            creates = isinstance(
                operation, (ops.CreateForeignKeyOp, ops.CreateUniqueConstraintOp)
            )
            if not creates and not (
                isinstance(operation, ops.DropConstraintOp)
                and operation.constraint_type in ("foreignkey", "unique")
            ):
                continue
            constraint = operation.to_constraint()
            table, name = _key(constraint.table), operation.constraint_name
            written = qualified_name(*table)
            default = unnamed_constraint_name(constraint)
            if isinstance(name, str) and name != default:
                continue
            if not creates and {column.name for column in constraint.columns} & dropped:
                container.ops.remove(operation)  # It goes with its column, whatever its name.
                continue
            if not isinstance(name, str):
                if (table, default) in ambiguous:
                    if not creates:
                        util.warn(
                            f"More than one constraint of {written} would be named {default}, so "
                            "SQLite cannot tell the name PostgreSQL gave this one. Write the "
                            "name in the revision."
                        )
                    continue
                operation.constraint_name = default
            if not creates and table in self.history.renamed:
                util.warn(
                    f"{default} is the name PostgreSQL gives that constraint of {written}, but "
                    "a revision renamed the table or one of its columns, which keeps the "
                    "earlier name. Check the name before applying the revision there."
                )

    def _restore(self, container: ops.OpContainer, unknown: dict[str, str]) -> None:
        for operation in container.ops:
            if isinstance(operation, ops.OpContainer):
                self._restore(operation, unknown)
            elif isinstance(operation, ops.AddColumnOp):
                self._require(operation.schema, operation.table_name, operation.column.name, unknown)
            elif isinstance(operation, ops.CreateTableOp):
                for column in operation.columns:
                    if isinstance(column, sa.Column):
                        self._require(operation.schema, operation.table_name, column.name, unknown)
            elif isinstance(operation, ops.AlterColumnOp):
                if operation.modify_type is not None or operation.modify_server_default is not False:
                    self._require(
                        operation.schema,
                        operation.table_name,
                        operation.column_name,
                        unknown,
                        default=operation.modify_server_default is not False,
                    )
            elif isinstance(operation, ops.CreateIndexOp):
                self._restore_index(operation, unknown)
            elif isinstance(operation, ops.CreateUniqueConstraintOp) and operation.constraint_name:
                table, name = operation.table_name, str(operation.constraint_name)
                if (declared := self.history.unique(operation.schema, table, name)) is None:
                    unknown[f"constraint {name}"] = self.history.why_unknown(operation.schema, table)
                else:
                    operation.kw = dict(declared.kw)

    def _require(
        self,
        schema: str | None,
        table: str,
        name: str,
        unknown: dict[str, str],
        *,
        default: bool = True,
    ) -> None:
        if self.history.column(schema, table, name) is None:
            unknown[f"{qualified_name(schema, table)}.{name}"] = self.history.why_unknown(schema, table)
        elif default and (schema_key(schema), table, name) in self._uncertain_defaults:
            unknown[f"{qualified_name(schema, table)}.{name}"] = (
                "its default differs from what the revisions declare")

    def _restore_index(self, operation: ops.CreateIndexOp, unknown: dict[str, str]) -> None:
        name = str(operation.index_name)
        if (declared := self.history.index(operation.schema, name)) is None:
            unknown[f"index {name}"] = self.history.why_unknown(operation.schema, operation.table_name)
            return
        operation.columns = list(declared.columns)
        operation.unique = declared.unique
        operation.kw = {
            **{key: value for key, value in declared.kw.items() if not key.startswith("sqlite_")},
            **{key: value for key, value in operation.kw.items() if key.startswith("sqlite_")},
        }


def _key(table: sa.Table) -> tuple[str | None, str]:
    return schema_key(table.schema), str(table.name)


def _is_integer(type_: Any) -> bool:
    return type_._type_affinity is sa.Integer


def _is_integer_key(column: sa.Column) -> bool:
    """An integer key stays INTEGER on SQLite, whatever its width on PostgreSQL."""
    return (
        column.primary_key
        and len(column.table.primary_key.columns) == 1
        and _is_integer(column.type)
        and column.type.compile(dialect=_SQLITE.dialect).upper() == "INTEGER"
    )


def _type_for_both(declared: Any, reflected: Any) -> Any:
    """The declared type, with SQLite's where that is not what the declared one creates."""
    if isinstance(declared, sa.types.TypeDecorator) and not type(declared).__module__.startswith(
        "sqlalchemy."
    ):
        # A revision must not need the application's type to be imported.
        on_postgresql = declared.compile(dialect=POSTGRESQL)
        plain = declared.impl_instance
        if plain.compile(dialect=POSTGRESQL) != on_postgresql:
            plain = declared.load_dialect_impl(POSTGRESQL)
        declared = plain
    try:
        on_sqlite = reflected.compile(dialect=_SQLITE.dialect)
    except CompileError:
        return declared
    try:
        if declared.compile(dialect=_SQLITE.dialect).upper() == on_sqlite.upper():
            return declared
    except CompileError:
        pass  # A type only PostgreSQL has.
    if "sqlite" in declared._variant_mapping:
        return declared
    return declared.with_variant(reflected, "sqlite")
