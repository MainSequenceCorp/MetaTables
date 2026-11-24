from typing import Any, Literal, Mapping, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from metatables.contracts.storage_layout import (
    POSTGRESQL_IDENTIFIER_MAX_LENGTH,
    POSTGRESQL_IDENTIFIER_RE,
    SECONDARY_INDEX_PHYSICAL_SUFFIX,
    default_secondary_index_name,
    derived_secondary_index_name_error,
)


class StorageLayoutValidationError(ValueError):
    def __init__(self, errors: Mapping[str, list[str]]):
        self.errors = {key: list(value) for key, value in errors.items()}
        super().__init__(str(self.errors))


class StrictStorageLayoutModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StorageLayoutTimeIndex(StrictStorageLayoutModel):
    name: str


class StorageLayoutIndexProgress(StrictStorageLayoutModel):
    grain: list[str]


class StorageLayoutUniqueness(StrictStorageLayoutModel):
    columns: list[str]


class StorageLayoutTailDelete(StrictStorageLayoutModel):
    scope_dimensions: list[str]


class StorageLayoutPartitioning(StrictStorageLayoutModel):
    strategy: Literal["backend_default", "none", "timescale_hypertable"] = (
        "backend_default"
    )


class StorageLayoutSecondaryIndex(StrictStorageLayoutModel):
    name: str
    columns: list[str]
    kind: Literal["lookup"] = "lookup"

    @model_validator(mode="after")
    def validate_secondary_index(self):
        if not self.name:
            raise ValueError("secondary index name is required")
        if not POSTGRESQL_IDENTIFIER_RE.match(self.name):
            raise ValueError(
                f"secondary index name {self.name!r} ({len(self.name)} characters) must be "
                "a valid PostgreSQL identifier: letters, digits and underscores, not "
                f"starting with a digit, at most {POSTGRESQL_IDENTIFIER_MAX_LENGTH} characters"
            )
        if not self.columns:
            raise ValueError("secondary index columns are required")
        return self


class PostgreSQLStorageHints(StrictStorageLayoutModel):
    time_index_method: Literal["brin"] = "brin"
    secondary_index_method: Literal["btree"] = "btree"
    uniqueness_method: Literal["btree"] = "btree"


class StorageLayoutBackendHints(StrictStorageLayoutModel):
    postgresql: PostgreSQLStorageHints = Field(default_factory=PostgreSQLStorageHints)


class DynamicTableStorageLayoutV1(StrictStorageLayoutModel):
    version: Literal[1]
    time_index: StorageLayoutTimeIndex
    identity_dimensions: list[str] = Field(default_factory=list)
    index_progress: StorageLayoutIndexProgress
    uniqueness: StorageLayoutUniqueness
    tail_delete: StorageLayoutTailDelete
    partitioning: StorageLayoutPartitioning = Field(
        default_factory=StorageLayoutPartitioning
    )
    secondary_indexes: list[StorageLayoutSecondaryIndex] = Field(default_factory=list)
    backend_hints: StorageLayoutBackendHints = Field(
        default_factory=StorageLayoutBackendHints
    )

    @model_validator(mode="after")
    def validate_internal_consistency(self):
        expected_columns = [self.time_index.name, *self.identity_dimensions]
        if self.index_progress.grain != self.identity_dimensions:
            raise ValueError("index_progress.grain must equal identity_dimensions")
        if self.uniqueness.columns != expected_columns:
            raise ValueError(
                "uniqueness.columns must equal the full time-first coordinate"
            )
        if self.tail_delete.scope_dimensions != self.identity_dimensions:
            raise ValueError(
                "tail_delete.scope_dimensions must equal identity_dimensions"
            )
        return self

    def validate_time_indexed_profile(
        self,
        *,
        time_index_name: str,
        index_names: Sequence[str],
        columns_by_name: Mapping[str, Any],
    ) -> "DynamicTableStorageLayoutV1":
        errors: dict[str, list[str]] = {}
        expected_dimensions = list(index_names or [])[1:]
        allowed_columns = set((columns_by_name or {}).keys())

        if self.time_index.name != time_index_name:
            errors.setdefault("time_index", []).append(
                "storage_layout.time_index.name must equal time_index_name."
            )
        if self.identity_dimensions != expected_dimensions:
            errors.setdefault("identity_dimensions", []).append(
                "storage_layout.identity_dimensions must equal index_names[1:]."
            )

        for column_name in [self.time_index.name, *self.identity_dimensions]:
            if column_name not in allowed_columns:
                errors.setdefault("columns", []).append(
                    f"Storage layout column '{column_name}' is not present in columns."
                )

        seen_secondary_index_names = set()
        for index_definition in self.secondary_indexes:
            if index_definition.name in seen_secondary_index_names:
                errors.setdefault("secondary_indexes", []).append(
                    f"Duplicate secondary index name '{index_definition.name}'."
                )
            seen_secondary_index_names.add(index_definition.name)
            for column_name in index_definition.columns:
                if column_name not in allowed_columns:
                    errors.setdefault("secondary_indexes", []).append(
                        f"Secondary index column '{column_name}' is not present in columns."
                    )

        if errors:
            raise StorageLayoutValidationError(errors)
        return self


def _pydantic_errors_to_dict(exc: ValidationError) -> dict[str, list[str]]:
    errors: dict[str, list[str]] = {}
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ())) or "storage_layout"
        errors.setdefault(location, []).append(str(error.get("msg", "Invalid value.")))
    return errors


def build_default_storage_layout(
    *,
    time_index_name: str,
    index_names: Sequence[str],
    partitioning_strategy: str = "backend_default",
) -> dict[str, Any]:
    identity_dimensions = list(index_names or [])[1:]
    secondary_indexes = []
    if identity_dimensions:
        secondary_indexes.append(
            {
                "name": default_secondary_index_name(identity_dimensions),
                "columns": identity_dimensions,
                "kind": "lookup",
            }
        )

    return {
        "version": 1,
        "time_index": {"name": time_index_name},
        "identity_dimensions": identity_dimensions,
        "index_progress": {"grain": identity_dimensions},
        "uniqueness": {"columns": [time_index_name, *identity_dimensions]},
        "tail_delete": {"scope_dimensions": identity_dimensions},
        "partitioning": {"strategy": partitioning_strategy},
        "secondary_indexes": secondary_indexes,
        "backend_hints": {
            "postgresql": {
                "time_index_method": "brin",
                "secondary_index_method": "btree",
                "uniqueness_method": "btree",
            },
        },
    }


def parse_storage_layout(
    storage_layout: Optional[Mapping[str, Any]],
    *,
    time_index_name: str,
    index_names: Sequence[str],
    columns_by_name: Mapping[str, Any],
) -> DynamicTableStorageLayoutV1:
    if not storage_layout:
        derived_name_error = derived_secondary_index_name_error(list(index_names or [])[1:])
        if derived_name_error:
            raise StorageLayoutValidationError({"secondary_indexes": [derived_name_error]})
        storage_layout = build_default_storage_layout(
            time_index_name=time_index_name,
            index_names=index_names,
        )
    try:
        layout = DynamicTableStorageLayoutV1.model_validate(storage_layout)
    except ValidationError as exc:
        raise StorageLayoutValidationError(_pydantic_errors_to_dict(exc)) from exc
    return layout.validate_time_indexed_profile(
        time_index_name=time_index_name,
        index_names=index_names,
        columns_by_name=columns_by_name,
    )


def _quote_postgresql_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def render_postgresql_physical_index_plan(
    storage_layout: DynamicTableStorageLayoutV1,
) -> dict[str, dict[str, str]]:
    time_index_name = storage_layout.time_index.name
    postgresql_hints = storage_layout.backend_hints.postgresql
    plan = {
        "time_idx": {
            "type": "INDEX",
            "query": (
                f"USING {postgresql_hints.time_index_method.upper()} "
                f"({_quote_postgresql_identifier(time_index_name)})"
            ),
        },
    }

    for secondary_index in storage_layout.secondary_indexes:
        physical_name = f"{secondary_index.name}{SECONDARY_INDEX_PHYSICAL_SUFFIX}"
        if len(physical_name) > POSTGRESQL_IDENTIFIER_MAX_LENGTH:
            # PostgreSQL would silently truncate the name; raise instead.
            raise StorageLayoutValidationError(
                {
                    "secondary_indexes": [
                        f"Physical index name {physical_name!r} ({len(physical_name)} "
                        "characters) exceeds the PostgreSQL limit of "
                        f"{POSTGRESQL_IDENTIFIER_MAX_LENGTH} characters. Use a secondary "
                        "index name of at most "
                        f"{POSTGRESQL_IDENTIFIER_MAX_LENGTH - len(SECONDARY_INDEX_PHYSICAL_SUFFIX)} "
                        "characters."
                    ]
                }
            )
        plan[physical_name] = {
            "type": "INDEX",
            "query": (
                f"USING {postgresql_hints.secondary_index_method.upper()} "
                "({})".format(
                    ", ".join(
                        _quote_postgresql_identifier(column_name)
                        for column_name in secondary_index.columns
                    )
                )
            ),
        }

    plan["time_identifier_ev_idx"] = {
        "type": "UNIQUE INDEX",
        "query": "({})".format(
            ", ".join(
                _quote_postgresql_identifier(column_name)
                for column_name in storage_layout.uniqueness.columns
            )
        ),
    }
    return plan


def normalize_storage_layout(
    storage_layout: Optional[Mapping[str, Any]],
    *,
    time_index_name: str,
    index_names: Sequence[str],
    columns_by_name: Mapping[str, Any],
) -> dict[str, Any]:
    return parse_storage_layout(
        storage_layout,
        time_index_name=time_index_name,
        index_names=index_names,
        columns_by_name=columns_by_name,
    ).model_dump(mode="json")


def render_physical_index_plan(
    storage_layout: Optional[Mapping[str, Any]],
    *,
    time_index_name: str,
    index_names: Sequence[str],
    columns_by_name: Mapping[str, Any],
) -> dict[str, dict[str, str]]:
    layout = parse_storage_layout(
        storage_layout,
        time_index_name=time_index_name,
        index_names=index_names,
        columns_by_name=columns_by_name,
    )
    return render_postgresql_physical_index_plan(layout)
