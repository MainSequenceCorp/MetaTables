"""The DataSource resource and the data source an operation runs against."""

from __future__ import annotations

import datetime
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, ClassVar

import pandas as pd
from mainsequence.client.base import BasePydanticModel
from mainsequence.client.exceptions import raise_for_response
from mainsequence.logconf import logger
from pydantic import Field

from metatables.client.endpoint import pin_api_endpoint
from metatables.models import base
from metatables.models.base import _MetaTablesBaseObjectOrm, _operation_data_source
from metatables.models.dtype_codec import TIMESTAMP_TZ, token_to_pandas_series
from metatables.models.payloads import _storage_time_indexed_contract


class DataSource(BasePydanticModel, _MetaTablesBaseObjectOrm):
    """API-owned effective storage descriptor with MetaTables operations."""
    uid: str
    data_source_uid: str | None = None
    display_name: str | None = None
    class_type: str | None = None
    status: str | None = None
    storage_access_mode: str | None = None

    FILTERSET_FIELDS: ClassVar[dict[str, list[str]]] = {"search": ["exact"]}
    configuration: dict | None = Field(default=None, repr=False)
    is_default: bool = False
    can_manage: bool = False
    created_at: datetime.datetime | None = None
    extra_arguments: dict | None = Field(default=None, repr=False, exclude=True)

    @classmethod
    def register(cls, *, display_name: str, class_type: str, configuration: dict,
                 storage_access_mode: str = "read_write", is_default: bool = False):
        return cls.create(display_name=display_name, class_type=class_type, configuration=configuration,
                          storage_access_mode=storage_access_mode, is_default=is_default)

    @pin_api_endpoint
    def configure(self, **changes):
        response = base.make_request(s=self.build_session(), loaders=self.LOADERS, r_type="PATCH",
            url=f"{self.get_object_url()}/{self.uid}/", payload={"json": changes})
        raise_for_response(response)
        return type(self)(**response.json())

    @pin_api_endpoint
    def check_connection(self):
        response = base.make_request(s=self.build_session(), loaders=self.LOADERS, r_type="POST",
            url=f"{self.get_object_url()}/{self.uid}/validate/", payload={"json": {}})
        raise_for_response(response)
        return type(self)(**response.json())

    STATUS_AVAILABLE: ClassVar[str] = "AVAILABLE"
    STORAGE_ACCESS_MODE_READ_WRITE: ClassVar[str] = "read_write"
    STORAGE_ACCESS_MODE_READ_ONLY: ClassVar[str] = "read_only"
    STORAGE_ACCESS_MODE_DISABLED: ClassVar[str] = "disabled"

    @property
    def allows_runtime_reads(self) -> bool:
        return self.storage_access_mode in {"read_write", "read_only"}

    @property
    def allows_runtime_writes(self) -> bool:
        return self.storage_access_mode == "read_write"



    def insert_data_into_table(
        self,
        serialized_data_frame: pd.DataFrame,
        table_update: Any,
        overwrite: bool,
        time_index_name: str,
        index_names: list,
        grouped_dates: dict,
        column_dtypes_map: Mapping[str, Any] | None = None,
        update_statistics: str | None = None,
        on_statistics: Callable[[dict], Any] | None = None,
    ):
        from metatables.models.updates import TimeIndexTableUpdate

        TimeIndexTableUpdate.post_data_frame_in_chunks(
            serialized_data_frame=serialized_data_frame,
            table_update=table_update,
            data_source=self,
            index_names=index_names,
            time_index_name=time_index_name,
            overwrite=overwrite,
            column_dtypes_map=column_dtypes_map,
            update_statistics=update_statistics,
            on_statistics=on_statistics,
        )


    def get_data_by_time_index(
        self,
        table_update: Any,
        start_date: datetime.datetime | None = None,
        end_date: datetime.datetime | None = None,
        great_or_equal: bool = True,
        less_or_equal: bool = True,
        columns: list[str] | None = None,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
        *, page_size: int = 500, max_rows: int | None = None,
        max_bytes: int | None = None, deadline_seconds: float | None = None,
    ) -> pd.DataFrame:
        df = table_update.get_data_between_dates_from_api(
            start_date=start_date,
            end_date=end_date,
            great_or_equal=great_or_equal,
            less_or_equal=less_or_equal,
            dimension_filters=dimension_filters,
            index_coordinates=index_coordinates,
            dimension_range_map=dimension_range_map,
            columns=columns, page_size=page_size, max_rows=max_rows,
            max_bytes=max_bytes, deadline_seconds=deadline_seconds,
        )
        if len(df) == 0:
            logger.warning(f"No data returned from remote API for {table_update.update_hash}")
            return df

        time_index_name, index_names, column_dtypes_map = _storage_time_indexed_contract(
            table_update.output_table
        )
        try:
            df[time_index_name] = token_to_pandas_series(
                df[time_index_name],
                TIMESTAMP_TZ,
                is_time_index=True,
            )
        except Exception as e:
            raise e
        columns_to_loop = set(columns or column_dtypes_map.keys()) | set(index_names)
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


@dataclass
class PodDataSource:
    """Session view of the API-selected DataSource; contains no storage engine."""
    data_source: DataSource | None = None

    def set_remote_db(self):
        from metatables.client.runtime_context import get_runtime_context
        return self._select(get_runtime_context())

    def _select(self, context):
        uid = context.require_data_source_uid()
        self.data_source = DataSource(**{**context.data_source, "uid": uid})
        return self.data_source


SessionDataSource = PodDataSource()


def get_session_data_source() -> DataSource:
    pinned = _operation_data_source.get()
    return pinned if pinned is not None else SessionDataSource.set_remote_db()


@contextmanager
def operation_data_source(context=None):
    """Answer every session-source lookup in the block with one API selection.

    A migration resolves its unbound models' DataSource once instead of once per
    model (MetaTables #63). ``context`` is a runtime context the caller already
    read; a nested block keeps the outer selection.
    """
    pinned = _operation_data_source.get()
    if pinned is not None:
        yield pinned
        return
    source = SessionDataSource.set_remote_db() if context is None else SessionDataSource._select(context)
    token = _operation_data_source.set(source)
    try:
        yield source
    finally:
        _operation_data_source.reset(token)


DataSource.model_rebuild()
