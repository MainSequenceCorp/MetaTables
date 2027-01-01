"""What a SQLite table declares and SQLAlchemy's reflection does not tell (#135).

A batch rebuild creates the table from its reflection. What that misses comes from the
table's own SQL and pragmas here, and is either kept or refused: never lost.
"""

from __future__ import annotations

import re
from copy import copy
from dataclasses import dataclass, field

from sqlalchemy import CheckConstraint, Integer, TextClause, UniqueConstraint, literal_column
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.types import BLOB, NullType, SchemaType, String, TypeDecorator

from metatables.contracts.namespaces import sqlite_table_name

_TOKEN = re.compile(
    r"--[^\n]*|/\*.*?(?:\*/|\Z)|'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\""
    r"|`(?:[^`]|``)*`|\[[^\]]*\]|[\w$]+|[^\s]",
    re.S,
)
# What text() reads as a parameter or as an escape: a colon before a word, a backslash before one.
_READ_BY_TEXT = re.compile(r"(?<![:\w$\\]):(?=[\w$]+(?![:\w$]))|\\(?=:)")
_TABLE_CONSTRAINTS = {"CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN"}


class VerbatimText(TextClause):
    """SQL as the database holds it, in which a colon never starts a parameter."""

    inherit_cache = True

    def __init__(self, sql):
        super().__init__("")
        self.text = sql


@compiles(VerbatimText)
def _verbatim_sql(element, compiler, **_kw):
    return compiler.post_process_text(element.text)


def verbatim(clause):
    """Reflected SQL as it was: text() turns the 1 of '{"a":1}' into a parameter, then NULL."""
    if type(clause) is TextClause and all(p.required for p in clause._bindparams.values()):
        if clause._bindparams:
            return VerbatimText(clause.text)
    return clause


def escaped(sql):
    """SQL to write inside text(), which then runs as written."""
    return _READ_BY_TEXT.sub(lambda match: f"\\{match.group()}", sql)


def _identifier(word):
    if word[0] in "\"`'":
        return word[1:-1].replace(word[0] * 2, word[0])
    return word[1:-1] if word[0] == "[" else word


def _definitions(sql):
    """The CREATE TABLE's definitions, as tokens with their depth and position."""
    depth, items = 0, [[]]
    for match in _TOKEN.finditer(sql):
        token = match.group()
        if token.startswith(("--", "/*")):
            continue
        if token == ")":
            depth -= 1
            if not depth:
                break
        if depth == 1 and token == ",":
            items.append([])
        elif depth:
            items[-1].append((depth, token, match))
        if token == "(":
            depth += 1
    return [item for item in items if item]


@dataclass
class TableDefinition:
    name: str
    collations: dict = field(default_factory=dict)
    computed: dict = field(default_factory=dict)
    actions: dict = field(default_factory=dict)
    uniques: list = field(default_factory=list)
    types: dict = field(default_factory=dict)
    rowid_key: str | None = None
    autoincrement: bool = False
    last_id: int | None = None

    @classmethod
    def read(cls, connection, inspector, table):
        found = connection.exec_driver_sql(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
            (table,),
        ).first()
        if found is None:
            return None
        self = cls(found[0])
        quoted = connection.dialect.identifier_preparer.quote_identifier(self.name)

        def pragma(name, argument=quoted):
            return connection.exec_driver_sql(f"PRAGMA {name}({argument})").all()

        def refuse(what):
            raise RuntimeError(
                f"SQLite cannot rebuild {table} without losing its {what}. "
                "Write that table's change as SQL in the revision."
            )

        columns = pragma("table_info")
        self.types = {row[1].lower(): str(row[2]).upper() for row in columns}
        items = _definitions(found[1])
        for item in items:
            if item[0][1].upper() in _TABLE_CONSTRAINTS:
                continue
            column = _identifier(item[0][1]).lower()
            top = [entry for entry in item[1:] if entry[0] == 1]
            for (_, word, _), (_, following, opened) in zip(top, top[1:]):
                if word.upper() == "COLLATE":
                    self.collations[column] = _identifier(following).upper()
                elif word.upper() == "AS" and following == "(":
                    closed = next(
                        match
                        for depth, token, match in item
                        if depth == 1 and token == ")" and match.start() > opened.start()
                    )
                    self.computed[column] = found[1][opened.end() : closed.start()].strip()

        words = [token.upper() for item in items for _, token, _ in item]
        for first, second, action in zip(words, words[1:], words[2:]):
            if (first, second) == ("ON", "CONFLICT") and action != "ABORT":
                refuse(f"ON CONFLICT {action} clause")
        if "AUTOINCREMENT" in words:
            self.autoincrement = True
            self.last_id = connection.exec_driver_sql(
                "SELECT seq FROM sqlite_sequence WHERE name = ?", (self.name,)
            ).scalar()
        deferrable = [
            key for key in inspector.get_foreign_keys(table) if "deferrable" in key["options"]
        ]
        if words.count("DEFERRABLE") > len(deferrable):
            refuse("foreign key's DEFERRABLE clause; declare that key with FOREIGN KEY (...)")

        rows, keys = pragma("foreign_key_list"), {}
        for number in {row[0] for row in rows}:
            parts = sorted((row for row in rows if row[0] == number), key=lambda row: row[1])
            key = tuple(row[3].lower() for row in parts), parts[0][2].lower()
            keys.setdefault(key, set()).add((parts[0][5], parts[0][6]))
        for key, actions in keys.items():
            if len(actions) > 1:
                refuse("foreign keys that differ only in their action")
            [self.actions[key]] = actions

        indexes = pragma("index_list")
        key_columns = [row[1] for row in columns if row[5]]
        if self.autoincrement and set(key_columns) & {row[3] for row in rows}:
            refuse("AUTOINCREMENT on a key that is also a foreign key")
        # SQLite's own test of a rowid alias: a key declared INTEGER that needs no index.
        if len(key_columns) == 1 and all(index[3] != "pk" for index in indexes):
            if self.types[key_columns[0].lower()] == "INTEGER":
                self.rowid_key = key_columns[0].lower()
        reflected = {
            tuple(name.lower() for name in unique["column_names"])
            for unique in inspector.get_unique_constraints(table)
        }
        for index in indexes:
            if index[3] not in ("pk", "u"):
                continue
            quote = connection.dialect.identifier_preparer.quote_identifier
            members = [row for row in pragma("index_xinfo", quote(index[1])) if row[5]]
            for member in members:
                if member[4].upper() != self.collations.get(member[2].lower(), "BINARY"):
                    refuse("COLLATE in a UNIQUE or PRIMARY KEY; declare it on the column")
            names = tuple(member[2] for member in members)
            if index[3] == "u" and tuple(name.lower() for name in names) not in reflected:
                self.uniques.append(names)
        return self

    def complete(self, table):
        """Give the reflected table what reflection left out."""
        for column in table.columns:
            name = column.name.lower()
            if isinstance(column.type, NullType):
                column.type = BLOB()  # no declared type has BLOB's affinity
            if collation := self.collations.get(name):
                if not isinstance(column.type, String):
                    raise RuntimeError(
                        f"SQLite cannot rebuild {self.name} without losing the COLLATE of "
                        f"{column.name}. Declare that column as text."
                    )
                column.type = copy(column.type)
                column.type.collation = collation
            if column.computed is not None and name in self.computed:
                column.computed.sqltext = literal_column(self.computed[name])
        for column in table.columns:
            if column.computed is None and column.server_default is not None:
                if type(column.server_default.arg) is TextClause:
                    column.server_default.arg = VerbatimText(column.server_default.arg.text)
        for constraint in table.constraints:
            if isinstance(constraint, CheckConstraint) and type(constraint.sqltext) is TextClause:
                constraint.sqltext = VerbatimText(constraint.sqltext.text)
        for constraint in table.foreign_key_constraints:
            names = tuple(str(name).lower() for name in constraint.column_keys)
            schema, _dot, parent = constraint.elements[0].target_fullname.rpartition(".")[0].rpartition(".")
            parent = sqlite_table_name(schema, parent).lower()
            if actions := self.actions.get((names, parent)):
                updated, deleted = (None if action == "NO ACTION" else action for action in actions)
                constraint.onupdate, constraint.ondelete = updated, deleted
                for element in constraint.elements:
                    element.onupdate, element.ondelete = updated, deleted
        for names in self.uniques:
            table.append_constraint(UniqueConstraint(*(table.columns[name] for name in names)))
        if self.autoincrement:
            table.dialect_options["sqlite"]["autoincrement"] = True

    def retyped(self, column, type_, dialect):
        """The type to create for a column whose type a revision changes."""
        column = column.lower()
        collation = self.collations.get(column)
        if column != self.rowid_key and not collation:
            return type_
        new = type_() if isinstance(type_, type) else type_
        new = new._variant_mapping.get("sqlite", new)
        if isinstance(new, TypeDecorator):
            new = new.load_dialect_impl(dialect)
        if column == self.rowid_key and new._type_affinity is Integer:
            # SQLite numbers only a key declared INTEGER, and that holds 64 bits already.
            return Integer()
        if collation and isinstance(new, String) and not new.collation:
            if not isinstance(new, SchemaType):
                new = copy(new)
                new.collation = collation
                return new
            raise RuntimeError(
                f"SQLite cannot rebuild {self.name} without losing the COLLATE of {column}. "
                "Give the new type that collation."
            )
        return type_

    def restore_last_id(self, connection):
        if self.last_id is None:
            return
        found = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
            (self.name,),
        ).scalar()
        if "AUTOINCREMENT" not in found.upper():
            return
        current = connection.exec_driver_sql(
            "SELECT max(seq) FROM sqlite_sequence WHERE name = ?", (self.name,)
        ).scalar()
        connection.exec_driver_sql("DELETE FROM sqlite_sequence WHERE name = ?", (self.name,))
        connection.exec_driver_sql(
            "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
            (self.name, max(self.last_id, current or 0)),
        )
