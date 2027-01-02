"""Engine-neutral physical outcomes, resources and backend interfaces."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from sqlalchemy import Connection, Engine
from sqlalchemy.engine import URL

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource


@dataclass(frozen=True)
class OperationContext:
    """A borrowed transaction is never committed or closed by a physical adapter."""

    source_uid: UUID
    owner: Literal["request", "adapter"] = "adapter"
    session: Session | None = None
    statement_timeout_ms: int = 15000

    def __post_init__(self):
        if (self.owner == "request") != (self.session is not None):
            raise ValueError("Request transaction ownership requires an explicit session")


@runtime_checkable
class TableBackend(Protocol):
    def context_for_catalog(self, session, context): ...
    def discover_relations(self, *, schema=None, context, external=False): ...
    def inspect_relations(self, *, schema=None, context, external=False): ...
    def introspect_relations(self, *, schema, names, context, external=False, check_read=True): ...
    def read_relation(self, *, table, selection, admission, context): ...

    def statistics(
        self,
        *,
        physical_schema: str | None,
        physical_table_name: str,
        time_index_name: str,
        identity_dimensions: tuple[str, ...],
        max_coordinates: int = 10000,
        column_types: Mapping[str, str] | None = None,
    ) -> PhysicalIndexStatistics: ...

    def tail(
        self,
        *,
        physical_schema: str | None,
        physical_table_name: str,
        time_index_name: str,
        identity_dimensions: Sequence[str],
        allowed_columns: Sequence[str],
        dimension_filters: Mapping[str, Sequence[object]] | None,
        columns: Sequence[str] | None,
        limit: int,
        offset: int,
        ascending: bool = False,
        column_types: Mapping[str, str] | None = None,
    ) -> PhysicalSnapshotPage: ...

    def drop_many(self, *, tables: Sequence[tuple[str, str]]) -> None: ...

    def create(
        self,
        *,
        schema_name: str | None,
        table_name: str,
        contract: Mapping[str, Any],
        management_mode: str = "platform_managed",
        foreign_key_targets: Mapping[str, tuple[str, str]] | None = None,
        if_not_exists: bool = True,
    ) -> dict[str, Any]: ...

    def write_chunk(
        self,
        *,
        physical_schema: str | None,
        physical_table_name: str,
        time_index_name: str,
        identity_dimensions: Sequence[str],
        allowed_columns: Sequence[str],
        records: Sequence[Mapping[str, object]],
        overwrite: bool,
        column_types: Mapping[str, str] | None = None,
    ) -> TimeIndexWriteSnapshot: ...

    def query(
        self,
        *,
        physical_schema: str | None,
        physical_table_name: str,
        time_index_name: str,
        identity_dimensions: Sequence[str],
        allowed_columns: Sequence[str],
        start_date: object | None = None,
        end_date: object | None = None,
        great_or_equal: bool = True,
        less_or_equal: bool = True,
        dimension_filters: Mapping[str, Sequence[object]] | None = None,
        index_coordinates: Sequence[Mapping[str, object]] | None = None,
        dimension_range_map: Sequence[Mapping[str, object]] | None = None,
        columns: Sequence[str] | None = None,
        limit: int = 500,
        offset: int = 0,
        latest: bool = False,
        column_types: Mapping[str, str] | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]: ...

    def introspect(
        self, *, physical_schema: str | None, physical_table_name: str
    ) -> dict[str, Any]: ...

    def introspect_many(
        self, *, physical_tables: Sequence[tuple[str | None, str]]
    ) -> dict[tuple[str | None, str], dict[str, Any] | PhysicalIntrospectionError]: ...

    def drop(self, *, physical_schema: str | None, physical_table_name: str) -> None: ...

    def delete_tail(
        self,
        *,
        physical_schema: str | None,
        physical_table_name: str,
        time_index_name: str,
        identity_dimensions: Sequence[str],
        after_date: object | None,
        dimension_filters: Mapping[str, Sequence[object]] | None,
        index_coordinates: Sequence[Mapping[str, object]] | None,
        dimension_range_map: Sequence[Mapping[str, object]] | None,
        column_types: Mapping[str, str] | None = None,
    ) -> TimeIndexDeleteSnapshot: ...
    def validate_registration(
        self, *, schema: str | None, contract: Mapping[str, Any], create: bool
    ) -> None: ...


@runtime_checkable
class SQLBackend(Protocol):
    def execute(self, **command) -> dict[str, Any]: ...
    def check_wire_contract(self, dialect, paramstyle) -> None: ...


@runtime_checkable
class AccessBackend(Protocol):
    def admit_relation_read(self, session, actor, table, *, external): ...

    def initialize(self, session: Session, *, revisions: list[str] | None = None) -> None: ...
    def check(self, session: Session, *, revisions: list[str] | None = None) -> int | None: ...
    def reconcile(self, session: Session, *, inspect_objects: bool = False) -> None: ...
    def admit(self, session: Session, actor: Any, *, write: bool) -> Any: ...
    def admit_committed(self, session: Session, actor: Any, *, write: bool) -> Any: ...


@runtime_checkable
class CatalogBackend(Protocol):
    transactional_ddl: bool
    default_schema: str | None
    namespaces_are_schemas: bool
    schema_case_sensitive: bool

    def container_exists(self, connection: Connection, name: str) -> bool: ...
    def create_container(self, connection: Connection, name: str) -> None: ...

    def create_engine(self, url: URL, *, native_values: bool = False) -> Engine: ...
    def open_engine(
        self,
        source: RuntimeDataSource,
        resources: Any,
        *,
        create: bool = False,
        workspace: Any = None,
    ) -> Engine | None: ...
    def open_reader(self, source: RuntimeDataSource, resources: Any) -> Engine: ...
    def validate_configuration(self, configuration: Any) -> None: ...
    def lock(self, session: Session) -> None: ...
    def lock_shared(self, session: Session, *, write=False) -> None: ...
    def schema(self, name: str | None) -> str | None: ...
    def bootstrap_lock(self, engine: Engine) -> AbstractContextManager[Any]: ...
    def migration_connection(self, engine: Engine) -> AbstractContextManager[Connection]: ...
    def schema_object_state(self, connection: Connection, name: str) -> Any: ...
    def column_type_matches(self, expected: Any, actual: Any, dialect: Any) -> bool: ...
    def index_names(self, inspector: Any, table: str) -> set[str]: ...
    def index_definitions(self, inspector: Any, table: str) -> dict[str, Any]: ...
    def validate_index(self, expected: Any, actual: Any) -> None: ...
    def check_constraints(self, inspector: Any, table: str) -> list[dict[str, Any]]: ...
    def registration_schema(self, source: RuntimeDataSource, name: str | None) -> str | None: ...
    def external_schema(self, source: RuntimeDataSource, name: str | None) -> str | None: ...
    def unique_constraints(
        self, inspector: Any, table: str, schema: str | None = None
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class DatabaseBackend(Protocol):
    source: RuntimeDataSource
    tables: TableBackend
    sql: SQLBackend
    catalog: CatalogBackend
    access: AccessBackend

    def validate(self) -> None: ...
    def has_timescale(self, *, resolve_host=None) -> bool: ...


class PhysicalConnectionUnavailable(RuntimeError):
    """A secret-safe physical connection failure."""

    def __init__(self) -> None:
        super().__init__("physical_connection_unavailable")


class CatalogConfigurationError(ValueError):
    """Actionable public configuration/schema error without driver diagnostics."""


class PhysicalIndexStatisticsError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class PhysicalIndexStatistics:
    global_max: str | None
    coordinate_max: dict[str, Any]


class TimeIndexReadError(RuntimeError):
    """A safe machine code for invalid input or physical query failure."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class PhysicalTableError(ValueError):
    """A code-only physical DDL error that cannot leak connection material."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class PhysicalTableOutcomeUnknown(PhysicalTableError):
    """The server may have committed even though its acknowledgement was lost."""

    def __init__(self):
        super().__init__("physical_table_outcome_unknown")


class TimeIndexWriteError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class TimeIndexWriteOutcomeUnknown(TimeIndexWriteError):
    def __init__(self):
        super().__init__("time_index_write_outcome_unknown")


class TimeIndexWriteFailed(TimeIndexWriteError):
    """The database failed a step of the write; nothing of the chunk was written (#201).

    ``step`` is where: prepare, lock, replace, insert or statistics. ``cause`` and
    ``database_code`` are ``database_failure``'s, which are safe to show. ``transient``
    says whether the cause can pass on its own, or is None when the cause is unknown.
    """

    STEPS = {
        "prepare": "preparing the write",
        "lock": "waiting for the table's lock",
        "replace": "deleting the rows it replaces",
        "insert": "inserting the rows",
        "statistics": "rebuilding the table's statistics",
    }
    CAUSES = {
        "lock_timeout": "another transaction held a lock on the table for too long",
        "deadlock": "the database ended it to resolve a conflict with another transaction",
        "statement_timeout": "the database did not finish in time",
        "connection_lost": "the connection to the database was lost",
        "resources_exhausted": "the database ran out of a resource",
        "permission_denied": "the database refused access",
        "constraint": "a constraint refused it",
        "invalid_value": "the database could not store a value",
        "schema_mismatch": "the table in the database differs from its catalog entry",
        "unknown": "the database reported an error",
    }

    def __init__(self, step: str, cause: str = "unknown", database_code: str | None = None):
        self.step, self.cause, self.database_code = step, cause, database_code
        super().__init__("physical_time_index_write_failed")

    @classmethod
    def from_error(cls, step: str, exc: BaseException) -> TimeIndexWriteFailed:
        from metatables.api.backend.backends.database_failures import database_failure

        return cls(step, *database_failure(exc))

    @property
    def transient(self) -> bool | None:
        from metatables.api.backend.backends.database_failures import TRANSIENT, UNKNOWN

        return None if self.cause == UNKNOWN else self.cause in TRANSIENT

    @property
    def message(self) -> str:
        code = f" ({self.database_code})" if self.database_code else ""
        return f"The write failed while {self.STEPS[self.step]}: {self.CAUSES[self.cause]}{code}."

    def detail(self) -> dict:
        return {
            "code": self.code, "step": self.step, "cause": self.cause, "transient": self.transient,
            "database_code": self.database_code, "message": self.message,
        }


class TimeIndexConstraintError(TimeIndexWriteError):
    """A constraint of the written table refused a row; nothing of the chunk was written.

    ``kind`` is foreign_key, unique, not_null, check or exclusion. The constraint's
    name, its columns and the refused value are set when the database tells them.
    """

    MESSAGES = {
        "foreign_key": "has no row in the table that foreign key {constraint} references",
        "unique": "is already a row of the table, or twice in the chunk ({constraint})",
        "not_null": "cannot be null",
        "check": "breaks check constraint {constraint}",
        "exclusion": "conflicts with a row under exclusion constraint {constraint}",
    }

    def __init__(self, kind, constraint=None, columns=(), value=None):
        self.kind, self.constraint = kind, constraint
        self.columns, self.value = tuple(columns), value
        super().__init__("time_index_constraint_violation")

    @property
    def message(self) -> str:
        subject = ", ".join(self.columns) or "A row"
        if self.value is not None:
            subject += f" = {self.value!r}" if not isinstance(self.value, list) else f" = {tuple(self.value)!r}"
        reason = self.MESSAGES[self.kind].format(constraint=self.constraint or "(unnamed)")
        return f"{subject} {reason}."

    def detail(self) -> dict:
        return {
            "code": self.code, "kind": self.kind, "constraint": self.constraint,
            "columns": list(self.columns), "value": self.value, "message": self.message,
        }


@dataclass(frozen=True)
class TimeIndexWriteSnapshot:
    inserted_count: int
    multi_index_stats: dict[str, Any]


class SQLExecutionError(ValueError):
    def __init__(self, detail="", *, code="invalid_sql", field=None, extra=None, **kwargs):
        self.code = code
        self.detail = detail or code
        # Secret-safe fields the route adds to the error body, such as a statement index.
        self.extra = dict(extra or {})
        super().__init__(self.detail)


@dataclass(frozen=True)
class PhysicalSnapshotPage:
    rows: tuple[dict[str, Any], ...]
    limit: int
    offset: int
    has_more: bool

    @property
    def next_offset(self) -> int | None:
        return self.offset + self.limit if self.has_more else None


class TimeIndexQueryError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class PhysicalIntrospectionError(RuntimeError):
    """A secret-safe physical introspection failure."""

    def __init__(self, code: str, *, other_schemas: Sequence[str] = ()) -> None:
        self.code = code
        # Where a same-named relation exists instead; a hint, not proof (#50).
        self.other_schemas = list(other_schemas)
        super().__init__(code)


class PhysicalTableDeleteError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class PhysicalTableDeleteOutcomeUnknown(PhysicalTableDeleteError):
    def __init__(self):
        super().__init__("physical_table_delete_outcome_unknown")


class TimeIndexDeleteError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class TimeIndexDeleteOutcomeUnknown(TimeIndexDeleteError):
    def __init__(self):
        super().__init__("time_index_delete_outcome_unknown")


@dataclass(frozen=True)
class TimeIndexDeleteSnapshot:
    deleted_count: int
    table_empty: bool
    multi_index_stats: dict[str, Any] | None
