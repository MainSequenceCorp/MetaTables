"""Time-index tables: their columns, profiles, registration request and resource."""

from __future__ import annotations

import copy
import datetime
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

import pandas as pd
from mainsequence.client.base import BasePydanticModel
from mainsequence.client.exceptions import raise_for_response
from mainsequence.client.utils import serialize_to_json
from pydantic import ConfigDict, Field, field_validator, model_validator

from metatables.client.endpoint import pin_api_endpoint
from metatables.models import base
from metatables.models.base import _MetaTablesBaseObjectOrm, _payload_json
from metatables.models.dtype_codec import (
    normalize_column_dtypes_map,
    normalize_dtype_token,
    token_to_pandas_series,
)
from metatables.models.meta_table import MetaTable
from metatables.models.payloads import (
    ManagedTimeIndexMetaTableCollectionCreateRow,
    MetaTableColumnPayload,
    SchemaManagementRequest,
    _contract_physical_schema,
    _normalize_registration_lifecycle,
    _normalize_time_indexed_cadence,
    _set_contract_physical_schema,
)
from metatables.models.statistics import UpdateStatistics, update_statistics_from_payload


class BaseColumnMetaData(BasePydanticModel):
    column_name: str = Field(
        ..., max_length=63, description="Name of the column in the TimeIndexMetaTable contract"
    )
    dtype: str = Field(
        ...,
        max_length=100,
        description="Portable data type from the TimeIndexMetaTable contract",
    )
    label: str | None = Field(None, max_length=250, description="Human‐readable label")
    description: str | None = Field(None, description="Longer description of the column")
    encryption: dict[str, Any] | None = Field(
        None, description="Set when values are encrypted in the application process (ADR 0025)."
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_contract_aliases(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        if data.get("column_name") in (None, "") and data.get("name") not in (None, ""):
            data["column_name"] = data["name"]
        if data.get("dtype") in (None, "") and data.get("data_type") not in (None, ""):
            data["dtype"] = data["data_type"]
        data.pop("name", None)
        data.pop("data_type", None)
        return data

    @field_validator("dtype")
    @classmethod
    def _normalize_dtype(cls, value: str) -> str:
        return normalize_dtype_token(value, remote=False, allow_naive_datetime=True)


class ColumnMetaData(BaseColumnMetaData, _MetaTablesBaseObjectOrm):
    ROOT_URL: ClassVar[str | None] = None
    source_config_id: int | None = Field(
        None,
        description="Backend primary key for the time-indexed profile projection",
    )


class TimeIndexMetaTableRegistrationRequest(BasePydanticModel):
    model_config = ConfigDict(extra="forbid")

    data_source_uid: str = Field(..., description="Public uid of the storage data source")
    physical_schema: str | None = Field(
        None,
        description=(
            "Physical database schema. This must match table_contract.physical.schema "
            "when both are provided."
        ),
    )
    identifier: str | None = Field(
        None,
        description=(
            "Optional published storage identifier. Non-empty values are "
            "unique per catalog."
        ),
    )
    namespaces: list[str] = Field(
        default_factory=list, description="Every namespace the table is created in (ADR 0028)."
    )
    description: str | None = Field(None, description="Optional storage description")
    labels: list[str] = Field(default_factory=list)
    protect_from_deletion: bool = False
    schema_management: SchemaManagementRequest | dict[str, Any] | None = Field(
        None,
        description=(
            "Formal schema lifecycle ownership contract. Use "
            "mode='alembic_managed' for time-indexed MetaTables created by "
            "an Alembic provider."
        ),
    )
    provisioning: dict[str, Any] = Field(
        default_factory=lambda: {"create_table": True, "if_not_exists": True}
    )
    time_index_name: str = Field(..., description="Canonical timestamp column name")
    cadence: str | None = Field(
        None,
        max_length=32,
        description=(
            "Optional time-indexed cadence token such as 1m, 5m, 1h, 1d, 1w, 1mo, 1q, or 1y."
        ),
    )
    table_contract: dict[str, Any] = Field(
        ...,
        description="Inherited MetaTable contract; owns table and column identity.",
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_flat_table_shape_fields(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        data.pop("storage_hash", None)
        forbidden = [
            field
            for field in ("columns", "index_names", "foreign_keys", "storage_layout")
            if field in data
        ]
        if forbidden:
            raise ValueError(
                "Time-indexed MetaTable registration uses table_contract for table shape. "
                f"Do not submit flat fields: {forbidden}."
            )
        table_contract = data.get("table_contract")
        if not isinstance(table_contract, Mapping):
            return data
        if "dynamic_table" in table_contract:
            raise ValueError(
                "Time-indexed MetaTable storage fields are first-class fields; do not nest "
                "dynamic_table inside table_contract."
            )
        forbidden_contract_fields = [
            field
            for field in ("index_names", "storage_layout", "physical_index_plan")
            if field in table_contract
        ]
        if forbidden_contract_fields:
            raise ValueError(
                "table_contract must be a MetaTable contract. Remove "
                f"time-indexed storage fields: {forbidden_contract_fields}."
            )
        normalized_contract = dict(table_contract)
        normalized_contract["table_kind"] = "time_indexed"
        normalized_contract.setdefault("version", "relational-table.v1")
        normalized_contract.setdefault("physical", {})
        data["table_contract"] = normalized_contract
        return data

    @model_validator(mode="after")
    def _normalize_physical_schema(self) -> TimeIndexMetaTableRegistrationRequest:
        contract_schema = _contract_physical_schema(self.table_contract)
        if self.physical_schema not in (None, "") and contract_schema not in (None, ""):
            if str(self.physical_schema) != str(contract_schema):
                raise ValueError("physical_schema must match table_contract.physical.schema.")
        if self.physical_schema in (None, "") and contract_schema not in (None, ""):
            self.physical_schema = str(contract_schema)
        elif self.physical_schema not in (None, "") and contract_schema in (None, ""):
            self.table_contract = _set_contract_physical_schema(
                self.table_contract,
                str(self.physical_schema),
            )
        return self

    @model_validator(mode="after")
    def _validate_lifecycle_intent(self) -> TimeIndexMetaTableRegistrationRequest:
        self.schema_management, self.provisioning = _normalize_registration_lifecycle(
            management_mode="platform_managed",
            schema_management=self.schema_management,
            provisioning=self.provisioning,
        )
        return self

    @field_validator("cadence")
    @classmethod
    def _normalize_cadence(cls, value: str | None) -> str | None:
        return _normalize_time_indexed_cadence(value)


def _payload_get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _column_contracts_from_dtype_map(
    column_dtypes_map: Mapping[str, Any],
    *,
    index_names: Sequence[str] | None = None,
    remote: bool,
    allow_naive_datetime: bool,
) -> list[dict[str, Any]]:
    normalized_dtypes = normalize_column_dtypes_map(
        column_dtypes_map,
        remote=remote,
        allow_naive_datetime=allow_naive_datetime,
    )
    index_name_set = {str(name) for name in (index_names or [])}
    return [
        {
            "name": str(column_name),
            "data_type": dtype,
            "nullable": str(column_name) not in index_name_set,
            "primary_key": False,
            "unique": False,
            "ordinal_position": position,
        }
        for position, (column_name, dtype) in enumerate(normalized_dtypes.items())
    ]


def _normalize_time_indexed_column_contracts(
    columns: Sequence[Mapping[str, Any] | Any],
    *,
    remote: bool,
    allow_naive_datetime: bool,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for position, column in enumerate(columns):
        name = _payload_get(column, "name") or _payload_get(column, "column_name")
        data_type = _payload_get(column, "data_type") or _payload_get(column, "dtype")
        if name in (None, ""):
            raise ValueError("TimeIndexMetaTable column contracts require a non-empty name.")
        if data_type in (None, ""):
            raise ValueError(f"TimeIndexMetaTable column {name!r} requires a data_type.")
        normalized.append(
            {
                "name": str(name),
                "data_type": normalize_dtype_token(
                    str(data_type),
                    remote=remote,
                    allow_naive_datetime=allow_naive_datetime,
                ),
                "backend_type": _payload_get(column, "backend_type"),
                "nullable": bool(_payload_get(column, "nullable", True)),
                "primary_key": bool(_payload_get(column, "primary_key", False)),
                "unique": bool(_payload_get(column, "unique", False)),
                "ordinal_position": int(_payload_get(column, "ordinal_position", position) or 0),
                "description": _payload_get(column, "description"),
                "label": _payload_get(column, "label"),
            }
        )
    return normalized


def _column_dtype_map_from_contracts(
    columns: Sequence[Mapping[str, Any] | Any],
    *,
    remote: bool,
    allow_naive_datetime: bool,
) -> dict[str, str]:
    return {
        column["name"]: column["data_type"]
        for column in _normalize_time_indexed_column_contracts(
            columns,
            remote=remote,
            allow_naive_datetime=allow_naive_datetime,
        )
    }


class TimeIndexedProfileBase:
    column_dtypes_map: dict[str, Any] = Field(
        default_factory=dict,
        description="Derived dtype map projected from canonical MetaTable columns",
    )
    columns: list[MetaTableColumnPayload] = Field(default_factory=list)
    index_names: list

    @model_validator(mode="before")
    @classmethod
    def _derive_column_dtypes_map_from_columns(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        if data.get("column_dtypes_map"):
            return data
        columns = data.get("columns")
        if isinstance(columns, Sequence) and not isinstance(columns, (str, bytes, bytearray)):
            data["column_dtypes_map"] = {
                str(_payload_get(column, "name") or _payload_get(column, "column_name")): (
                    _payload_get(column, "data_type") or _payload_get(column, "dtype")
                )
                for column in columns
                if _payload_get(column, "name") or _payload_get(column, "column_name")
            }
        return data

    @field_validator("column_dtypes_map")
    @classmethod
    def _normalize_column_dtypes_map(cls, value: dict[str, Any]) -> dict[str, str]:
        return normalize_column_dtypes_map(value, remote=False, allow_naive_datetime=True)


class TimeIndexedProfile(TimeIndexedProfileBase, BasePydanticModel):
    """Read-only TimeIndexMetaTable profile.

    This is a value object returned by TimeIndexMetaTable responses. It is not a
    public REST resource; operations such as stats reads and column metadata
    updates are routed through TimeIndexMetaTable.
    """

    time_index_meta_table_uid: str | None = Field(
        None, description="Canonical public uid of the related TimeIndexMetaTable"
    )
    time_index_name: str = Field(..., max_length=100, description="Time index name")
    cadence: str | None = Field(
        None,
        max_length=32,
        description="Optional declared cadence for the time-indexed table.",
    )
    last_time_index_value: datetime.datetime | None = Field(
        None, description="Last time index value"
    )
    earliest_index_value: datetime.datetime | None = Field(None, description="Earliest index value")
    storage_layout: dict[str, Any] | None = Field(
        None, description="Server-derived logical storage layout"
    )
    physical_index_plan: dict[str, Any] | None = Field(
        None, description="Server-rendered physical index plan"
    )

    @field_validator("cadence")
    @classmethod
    def _normalize_cadence(cls, value: str | None) -> str | None:
        return _normalize_time_indexed_cadence(value)

    multi_index_stats: dict[str, Any] | None = Field(
        None, description="Canonical multi-index progress statistics"
    )
    multi_index_column_stats: dict[str, Any] | None = Field(
        None, description="Column-level multi-index statistics"
    )
    columns_metadata: list[ColumnMetaData] | None = None

    column_index_names: list | None = [None]


class TimeIndexMetaTable(MetaTable):
    ENDPOINT: ClassVar[str] = "time-index-meta-tables"
    COLLECTION_CREATE_ROW_MODEL: ClassVar[type[ManagedTimeIndexMetaTableCollectionCreateRow]] = (
        ManagedTimeIndexMetaTableCollectionCreateRow
    )
    FILTERSET_FIELDS: ClassVar[dict[str, list[str]]] = {
        "identifier": ["in", "exact", "contains"],
        "uid": ["in", "exact"],
        "data_source__uid": ["in", "exact"],
        "namespace": ["exact", "contains", "in", "isnull"],
        "physical_schema": ["exact", "in"],
        "physical_table_name": ["exact", "contains", "in"],
        "labels": ["exact", "in", "contains"],
    }
    FILTER_VALUE_NORMALIZERS: ClassVar[dict[str, str]] = {
        "uid": "uid",
        "uid__in": "uid",
        "data_source__uid": "uid",
        "data_source__uid__in": "uid",
        "physical_schema": "str",
        "physical_schema__in": "str",
        "labels": "str",
        "labels__in": "str",
        "labels__contains": "str",
    }
    build_configuration_json_schema: dict[str, Any] | None = Field(
        None,
        description="JSON schema describing the TimeIndexTableUpdater update build configuration.",
    )
    source_class_name: str | None = None
    cadence: str | None = Field(
        None,
        max_length=32,
        description="Optional declared cadence for the time-indexed table.",
    )
    time_indexed_profile: TimeIndexedProfile | None = None
    table_index_names: dict | None = None

    # TS specifi
    compression_policy_config: dict | None = None
    retention_policy_config: dict | None = None

    _drop_indices: bool = False  # for direct incertion we can pass this values
    _rebuild_indices: bool = False  # for direct incertion we can pass this values

    @field_validator("cadence")
    @classmethod
    def _normalize_cadence(cls, value: str | None) -> str | None:
        return _normalize_time_indexed_cadence(value)

    @model_validator(mode="after")
    def _validate_time_indexed_profile_identity(self) -> TimeIndexMetaTable:
        profile = self.time_indexed_profile
        if (
            self.uid is not None
            and profile is not None
            and profile.time_index_meta_table_uid is not None
            and str(profile.time_index_meta_table_uid) != str(self.uid)
        ):
            raise ValueError(
                "time_indexed_profile.time_index_meta_table_uid must match TimeIndexMetaTable.uid."
            )
        return self

    def _time_indexed_storage_layout(self) -> dict[str, Any]:
        profile = self.time_indexed_profile
        if profile is not None and isinstance(profile.storage_layout, Mapping):
            return dict(profile.storage_layout)
        return {}

    @property
    def time_index_name(self) -> str | None:
        profile = self.time_indexed_profile
        if profile is not None and profile.time_index_name:
            return str(profile.time_index_name)
        return None

    @property
    def index_names(self) -> list[str]:
        profile = self.time_indexed_profile
        if profile is not None and profile.index_names:
            return [str(name) for name in profile.index_names]
        return []

    @property
    def column_dtypes_map(self) -> dict[str, str]:
        profile = self.time_indexed_profile
        if profile is not None and profile.column_dtypes_map:
            return normalize_column_dtypes_map(
                profile.column_dtypes_map,
                remote=False,
                allow_naive_datetime=True,
            )

        if self.columns:
            return _column_dtype_map_from_contracts(
                self.columns,
                remote=False,
                allow_naive_datetime=True,
            )

        contract_columns = (
            self.table_contract.get("columns") if isinstance(self.table_contract, Mapping) else None
        )
        if isinstance(contract_columns, Sequence) and not isinstance(
            contract_columns, (str, bytes, bytearray)
        ):
            return _column_dtype_map_from_contracts(
                contract_columns,
                remote=False,
                allow_naive_datetime=True,
            )
        return {}

    def _require_time_indexed_table_contract(self) -> tuple[str, list[str], dict[str, str]]:
        profile = self.time_indexed_profile
        if profile is None:
            raise ValueError(
                "TimeIndexMetaTable contract is incomplete: expected registered "
                "storage profile with time_index_name and index_names, got no "
                "time_indexed_profile."
            )

        time_index_name = profile.time_index_name
        index_names = [str(name) for name in profile.index_names]
        if not time_index_name or not index_names:
            raise ValueError(
                "TimeIndexMetaTable contract is incomplete: expected index_names "
                "from registered storage profile."
            )

        column_dtypes_map = normalize_column_dtypes_map(
            profile.column_dtypes_map,
            remote=False,
            allow_naive_datetime=True,
        )
        if not column_dtypes_map:
            raise ValueError(
                "TimeIndexMetaTable is missing its time-indexed table contract. "
                "Expected column_dtypes_map from registered storage profile."
            )
        return str(time_index_name), index_names, column_dtypes_map

    @staticmethod
    def _date_for_payload(value: Any) -> Any:
        if isinstance(value, datetime.datetime):
            return int(value.timestamp())
        return value

    @classmethod
    def _normalize_dimension_range_map(
        cls,
        dimension_range_map: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]] | None:
        if dimension_range_map is None:
            return None

        normalized = copy.deepcopy(dimension_range_map)
        for descriptor in normalized:
            for key in ("start_date", "end_date"):
                if key in descriptor:
                    descriptor[key] = cls._date_for_payload(descriptor[key])
        return normalized

    def _identity_dimensions_from_time_indexed_profile(self) -> list[str]:
        profile = self.time_indexed_profile
        if profile is None:
            raise ValueError(
                "Cannot validate dimension_range_map because TimeIndexMetaTable "
                "is missing time_indexed_profile."
            )

        time_index_name = str(profile.time_index_name)
        index_names = [str(name) for name in profile.index_names]
        if not time_index_name or not index_names:
            raise ValueError(
                "Cannot validate dimension_range_map because TimeIndexMetaTable "
                "time_indexed_profile is missing time_index_name or index_names."
            )
        return [name for name in index_names if name != time_index_name]

    def _validate_dimension_range_map_coordinates(
        self,
        dimension_range_map: list[dict[str, Any]] | None,
    ) -> None:
        if not dimension_range_map:
            return

        expected_dimensions = self._identity_dimensions_from_time_indexed_profile()
        if not expected_dimensions:
            return

        for position, descriptor in enumerate(dimension_range_map):
            coordinate = descriptor.get("coordinate") if isinstance(descriptor, Mapping) else None
            provided_dimensions = (
                [str(name) for name in coordinate.keys()] if isinstance(coordinate, Mapping) else []
            )
            provided_set = set(provided_dimensions)
            missing_dimensions = [
                dimension for dimension in expected_dimensions if dimension not in provided_set
            ]
            if missing_dimensions:
                raise ValueError(
                    "dimension_range_map coordinate is incomplete for "
                    "TimeIndexMetaTable read. "
                    f"Entry {position} expected identity dimensions "
                    f"{expected_dimensions!r}; provided {provided_dimensions!r}; "
                    f"missing {missing_dimensions!r}."
                )

    def _build_dimension_payload(
        self,
        *,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if dimension_filters is not None:
            payload["dimension_filters"] = dimension_filters
        if index_coordinates is not None:
            payload["index_coordinates"] = index_coordinates
        if dimension_range_map is not None:
            self._validate_dimension_range_map_coordinates(dimension_range_map)
            payload["dimension_range_map"] = self._normalize_dimension_range_map(
                dimension_range_map
            )
        return payload

    @classmethod
    @pin_api_endpoint
    def get_or_create(cls, **kwargs):
        kwargs = base._with_current_metatable_code_repository_context(kwargs)
        url = cls.get_object_url() + "/get-or-create/"
        payload = {"json": serialize_to_json(kwargs)}
        s = cls.build_session()
        r = base.make_request(s=s, loaders=cls.LOADERS, r_type="POST", url=url, payload=payload)
        if r.status_code not in [201, 200]:
            raise_for_response(r, payload=payload)

        data = r.json()
        return cls(**data)

    @classmethod
    @pin_api_endpoint
    def register(
        cls,
        request: TimeIndexMetaTableRegistrationRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> TimeIndexMetaTable:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        unvalidated_payload = _payload_json(request) if request is not None else dict(kwargs)
        if "code_repository_context" in unvalidated_payload:
            raise ValueError(
                "code_repository_context is SDK-controlled and cannot be supplied by the caller."
            )
        payload = TimeIndexMetaTableRegistrationRequest.model_validate(unvalidated_payload)
        payload_json = base._with_current_metatable_code_repository_context(payload)
        request_payload = {"json": serialize_to_json(payload_json)}
        response = base.make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="POST",
            url=f"{cls.get_object_url()}/register/",
            payload=request_payload,
            time_out=timeout,
        )
        if response.status_code not in (200, 201):
            raise_for_response(response, payload=request_payload)
        return cls(**response.json())

    @pin_api_endpoint
    def get_data_updates(self, *, timeout: int | None = None) -> UpdateStatistics:
        """Fetch update-progress statistics for this TimeIndexMetaTable table."""
        if self.uid is None:
            raise ValueError("TimeIndexMetaTable must have a uid before fetching update stats.")

        cls = type(self)
        url = f"{cls.get_object_url()}/{self._public_uid()}/get-stats/"
        response = base.make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="GET",
            url=url,
            time_out=timeout,
        )
        raise_for_response(response)
        return update_statistics_from_payload(response.json())

    @pin_api_endpoint
    def delete_after_date(
        self,
        after_date: str | datetime.datetime,
        *,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """
        Delete rows at or after a cutoff timestamp from this TimeIndexMetaTable table.

        This is a backend tail-delete operation:

        - it hits the TimeIndexMetaTable backend delete-after-date route
        - `after_date` is the inclusive cutoff
        - there is no `end_date`; this is not arbitrary range deletion
        - for multi-index tables, pass `dimension_filters` or
          `index_coordinates` to scope the tail delete

        The authenticated user must have edit access to this TimeIndexMetaTable.

        The returned payload contains the authoritative post-delete table stats,
        including `deleted_count`, `table_empty`, and index metadata. Consumers
        can use those stats to update visible table metadata or refetch the table
        detail after the delete.
        """
        if self.uid is None:
            raise ValueError(
                "TimeIndexMetaTable must have a uid before deleting rows after a date."
            )

        payload_body: dict[str, Any] = {
            "after_date": after_date.isoformat()
            if isinstance(after_date, datetime.datetime)
            else after_date
        }
        payload_body.update(
            self._build_dimension_payload(
                dimension_filters=dimension_filters,
                index_coordinates=index_coordinates,
                dimension_range_map=dimension_range_map,
            )
        )

        cls = type(self)
        url = f"{cls.get_object_url()}/{self._public_uid()}/delete-after-date/"
        r = base.data_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="POST",
            url=url,
            payload={"json": payload_body},
            time_out=timeout,
        )
        raise_for_response(r, payload=payload_body)
        return r.json()

    @pin_api_endpoint
    def get_timescale_policies(self, *, timeout: int | None = None) -> dict[str, Any]:
        """
        Read this table's TimescaleDB compression and retention policies.

        The result contains `eligibility`, both policies, the derived compression
        settings, compression stats and the status of the table's Timescale jobs.
        Only tables on a TimescaleDB DataSource have policies.
        """
        url = f"{MetaTable.get_object_url()}/{self._public_uid()}/timescale-policies/"
        cls = type(self)
        r = base.data_request(
            s=cls.build_session(), loaders=cls.LOADERS, r_type="GET", url=url, time_out=timeout,
            retry_safe=True,
        )
        raise_for_response(r)
        return r.json()

    @pin_api_endpoint
    def set_timescale_policies(
        self,
        *,
        compression: Mapping[str, Any] | None = None,
        retention: Mapping[str, Any] | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """
        Replace this table's TimescaleDB compression and retention policies.

        Each policy is a mapping such as `{"after": "30 days"}` with optional
        `schedule_interval`, `initial_start` and `timezone`. `None` removes the
        policy. Retention permanently drops chunks older than its `after` on every
        run. Requires Writer access; returns the same payload as
        `get_timescale_policies()`. The request replaces the whole state, so it is
        safe to retry.
        """
        def policy(value: Mapping[str, Any] | None) -> dict[str, Any]:
            body = dict(value or {"after": None})
            start = body.get("initial_start")
            if isinstance(start, datetime.datetime):
                body["initial_start"] = start.isoformat()
            return body

        payload_body = {"compression": policy(compression), "retention": policy(retention)}
        url = f"{MetaTable.get_object_url()}/{self._public_uid()}/timescale-policies/"
        cls = type(self)
        r = base.data_request(
            s=cls.build_session(), loaders=cls.LOADERS, r_type="PUT", url=url,
            payload={"json": payload_body}, time_out=timeout, retry_safe=True,
        )
        raise_for_response(r, payload=payload_body)
        return r.json()

    def delete_table(self):

        self.delete()

    @staticmethod
    def map_columns_to_df(
        df,
        column_dtypes_map: dict,
        time_index_name: str,
        index_names: list[str],
    ) -> pd.DataFrame:
        columns_to_loop = column_dtypes_map.keys()
        for c, c_type in column_dtypes_map.items():
            if c not in columns_to_loop:
                continue
            if c in df.columns:
                df[c] = token_to_pandas_series(
                    df[c],
                    c_type,
                    is_time_index=c == time_index_name,
                )
        df = df.set_index(index_names)
        return df

    @pin_api_endpoint
    def get_last_observation(
        self,
        *,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
        timeout=None,
    ):
        base_url = self.get_object_url()
        payload = {
            "json": self._build_dimension_payload(
                dimension_filters=dimension_filters,
                index_coordinates=index_coordinates,
                dimension_range_map=dimension_range_map,
            )
        }
        s = self.build_session()
        url = f"{base_url}/{self._public_uid()}/get-last-observation/"
        r = base.data_request(retry_safe=True,
            r_type="POST",
            url=url,
            payload=payload,
            s=s,
            loaders=self.LOADERS,
            time_out=timeout,
        )
        if r.status_code != 200:
            raise Exception(f"Error in request {r.text}")
        df = pd.DataFrame(r.json())
        if df.empty:
            return df
        time_index_name, index_names, column_dtypes_map = (
            self._require_time_indexed_table_contract()
        )
        try:
            df[time_index_name] = pd.to_datetime(df[time_index_name], format="ISO8601")
        except Exception as e:
            raise e

        df = self.map_columns_to_df(
            df=df,
            column_dtypes_map=column_dtypes_map,
            time_index_name=time_index_name,
            index_names=index_names,
        )

        from metatables.models.encryption import decrypt_frame
        return decrypt_frame(df, table=self)

    @classmethod
    @pin_api_endpoint
    def _iter_date_pages(
        cls, url, start_date=None, end_date=None, great_or_equal=None, less_or_equal=None,
        dimension_filters=None, index_coordinates=None, dimension_range_map=None,
        columns=None, table_update_uid=None, *, page_size=500, max_rows=None,
        max_bytes=None, deadline_seconds=None,
    ):
        from metatables.client.transfer import DEFAULT_LIMITS, CollectionBudget
        if not 1 <= page_size <= DEFAULT_LIMITS.max_page_rows:
            raise ValueError("page_size must be between 1 and 10000")
        budget = CollectionBudget(max_rows, max_bytes, deadline_seconds)
        session = cls.build_session()
        ranges = (dimension_range_map[n:n + 100] for n in range(0, len(dimension_range_map), 100)) if dimension_range_map else (None,)
        for selection in ranges:
            offset = 0
            while True:
                budget.check()
                body = dict(start_date=start_date.timestamp() if start_date else None,
                            end_date=end_date.timestamp() if end_date else None,
                            great_or_equal=great_or_equal, less_or_equal=less_or_equal,
                            columns=columns, limit=page_size, offset=offset)
                for key, value in (("dimension_filters", dimension_filters),
                                   ("index_coordinates", index_coordinates),
                                   ("dimension_range_map", selection),
                                   ("table_update_uid", table_update_uid)):
                    if value is not None:
                        body[key] = str(value) if key == "table_update_uid" else value
                with budget.window():
                    response = base.data_request(s=session, loaders=cls.LOADERS, r_type="POST",
                                            url=url, payload={"json": body}, retry_safe=True)
                if response.status_code != 200:
                    raise_for_response(response)
                page = response.json()
                rows = page.get("results", [])
                budget.add(rows)
                next_offset = page.get("next_offset")
                if next_offset is not None and (not rows or next_offset <= offset):
                    raise ValueError("Server returned a non-progressing page.")
                yield rows, page.get("output_table")
                if next_offset is None:
                    break
                offset = next_offset

    @classmethod
    @pin_api_endpoint
    def _get_data_between_dates_common(cls, url, start_date=None, end_date=None,
        great_or_equal=None, less_or_equal=None, dimension_filters=None,
        index_coordinates=None, dimension_range_map=None, columns=None,
        table_update_uid=None, *, page_size=500, max_rows=None, max_bytes=None,
        deadline_seconds=None):
        """Collect a complete result within explicit row, byte and elapsed budgets."""
        rows, output = [], None
        for batch, metadata in cls._iter_date_pages(url, start_date, end_date,
            great_or_equal, less_or_equal, dimension_filters, index_coordinates,
            dimension_range_map, columns, table_update_uid, page_size=page_size,
            max_rows=max_rows, max_bytes=max_bytes, deadline_seconds=deadline_seconds):
            rows.extend(batch)
            output = metadata or output
        frame = pd.DataFrame(rows)
        return (frame, cls(**output) if output else None) if table_update_uid is not None else frame

    @pin_api_endpoint
    def iter_batches(self, *, start_date=None, end_date=None, great_or_equal=None,
                     less_or_equal=None, dimension_filters=None, index_coordinates=None,
                     dimension_range_map=None, columns=None, page_size=500,
                     max_rows=None, max_bytes=None, deadline_seconds=None):
        """Yield typed time-index frames; close the iterator or break to stop reads.

        Pages are offset-based and do not provide a cross-request snapshot.
        There is no prefetch; at most one page is retained by this iterator.
        """
        url = self.get_object_url() + f"/{self._public_uid()}/get-data-between-dates-from-remote/"
        dimensions = self._build_dimension_payload(dimension_filters=dimension_filters,
            index_coordinates=index_coordinates, dimension_range_map=dimension_range_map)
        time_name, index_names, dtypes = self._require_time_indexed_table_contract()
        for rows, _ in self._iter_date_pages(url, start_date, end_date, great_or_equal,
            less_or_equal, columns=columns, page_size=page_size, max_rows=max_rows,
            max_bytes=max_bytes, deadline_seconds=deadline_seconds, **dimensions):
            if rows:
                from metatables.models.encryption import decrypt_frame
                yield decrypt_frame(self.map_columns_to_df(df=pd.DataFrame(rows), column_dtypes_map=dtypes,
                                                           time_index_name=time_name, index_names=index_names),
                                    table=self)

    def get_data_between_dates_from_api(
        self,
        start_date: datetime.datetime = None,
        end_date: datetime.datetime = None,
        great_or_equal: bool = None,
        less_or_equal: bool = None,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
        columns: list = None,
        *, page_size: int = 500, max_rows: int | None = None,
        max_bytes: int | None = None, deadline_seconds: float | None = None,
    ):
        """Read remote rows through the canonical detail action.

        Columns encrypted in the application process (ADR 0025) are decrypted when
        this process can read their Secret; ``frame.attrs["undecrypted_columns"]``
        names the rest.
        """
        url = self.get_object_url() + f"/{self._public_uid()}/get-data-between-dates-from-remote/"
        dimension_payload = self._build_dimension_payload(
            dimension_filters=dimension_filters,
            index_coordinates=index_coordinates,
            dimension_range_map=dimension_range_map,
        )

        frame = self._get_data_between_dates_common(
            url=url,
            page_size=page_size, max_rows=max_rows, max_bytes=max_bytes, deadline_seconds=deadline_seconds,
            start_date=start_date,
            end_date=end_date,
            great_or_equal=great_or_equal,
            less_or_equal=less_or_equal,
            dimension_filters=dimension_payload.get("dimension_filters"),
            index_coordinates=dimension_payload.get("index_coordinates"),
            dimension_range_map=dimension_payload.get("dimension_range_map"),
            columns=columns,
            table_update_uid=None,
        )
        from metatables.models.encryption import decrypt_frame
        return decrypt_frame(frame, table=self)

    @classmethod
    def get_data_between_dates_from_table_update(
        cls,
        table_update_uid: str,
        start_date: datetime.datetime = None,
        end_date: datetime.datetime = None,
        great_or_equal: bool = None,
        less_or_equal: bool = None,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
        columns: list = None,
        *, page_size: int = 500, max_rows: int | None = None,
        max_bytes: int | None = None, deadline_seconds: float | None = None,
    ) -> tuple[pd.DataFrame, TimeIndexMetaTable | None]:
        """
        Fetch rows from the output table of one canonical table-update UID.
        """
        if table_update_uid in (None, ""):
            raise ValueError(
                "get_data_between_dates_from_table_update requires a TimeIndexTableUpdate uid."
            )
        url = cls.get_object_url() + "/get-data-between-dates-from-table-update/"
        dimension_range_map = cls._normalize_dimension_range_map(dimension_range_map)

        frame, table = cls._get_data_between_dates_common(
            url=url,
            page_size=page_size, max_rows=max_rows, max_bytes=max_bytes, deadline_seconds=deadline_seconds,
            start_date=start_date,
            end_date=end_date,
            great_or_equal=great_or_equal,
            less_or_equal=less_or_equal,
            dimension_filters=dimension_filters,
            index_coordinates=index_coordinates,
            dimension_range_map=dimension_range_map,
            columns=columns,
            table_update_uid=table_update_uid,
        )
        if table is not None:
            from metatables.models.encryption import decrypt_frame
            frame = decrypt_frame(frame, table=table)
        return frame, table


TimeIndexedProfile.model_rebuild()
TimeIndexMetaTable.model_rebuild()
TimeIndexMetaTableRegistrationRequest.model_rebuild()
