"""Table updates, their details and their runs."""

from __future__ import annotations

import concurrent.futures
import datetime
from collections.abc import Callable, Mapping, Sequence
from contextvars import copy_context
from typing import Any, ClassVar, TypedDict
from uuid import UUID

import numpy as np
import pandas as pd
from mainsequence.client.base import BasePydanticModel
from mainsequence.client.exceptions import raise_for_response
from mainsequence.client.utils import serialize_to_json
from mainsequence.logconf import logger
from pydantic import BaseModel, ConfigDict, Field, field_validator

from metatables.client.endpoint import pin_api_endpoint
from metatables.models import base
from metatables.models.base import (
    TimeIndexedProfileDoesNotExist,
    UpdateExecutionActiveError,
    _MetaTablesBaseObjectOrm,
    _require_public_uid,
)
from metatables.models.data_source import DataSource
from metatables.models.dtype_codec import (
    pandas_dtypes_to_column_map,
    prepare_dataframe_for_remote_write,
    record_definitions_to_column_dtypes_map,
)
from metatables.models.statistics import (
    BaseUpdateStatistics,
    UpdateStatistics,
    combine_index_min_max_stats,
    compressed_update_statistics,
    get_index_progress_chunk_stats,
    update_statistics_from_payload,
)
from metatables.models.time_index import (
    TimeIndexedProfile,
    TimeIndexMetaTable,
    _column_contracts_from_dtype_map,
    _column_dtype_map_from_contracts,
)

# Global executor (or you could define one on your class)
_executor = concurrent.futures.ThreadPoolExecutor(max_workers=5)


def _hydrated_output_table(table_update: Any) -> Any:
    """The update's output table with its columns, read once when only its UID is known.

    Encrypted columns (ADR 0025) are found in the catalog's column contracts, so a
    write must know them before any row leaves the process.
    """
    output_table = getattr(table_update, "output_table", None)
    if output_table is None or isinstance(output_table, str | UUID):
        uid = output_table if output_table is not None else getattr(table_update, "output_table_uid", None)
        if uid in (None, ""):
            return None
        output_table = TimeIndexMetaTable.get_by_uid(str(uid))
        if hasattr(table_update, "output_table"):
            table_update.output_table = output_table
    return output_table


class UpdateNodeRef(TypedDict):
    uid: str
    node_type: str
    update_hash: str
    physical_table_name: str | None


class TableUpdateNode(BasePydanticModel):
    model_config = ConfigDict(extra="forbid")

    uid: str | None = Field(None, description="Public uid of this update node")
    update_hash: str = Field(..., max_length=63, description="Max length of PostgreSQL table name")
    build_configuration: dict[str, Any] = Field(..., description="Configuration in JSON format")
    ogm_dependencies_linked: bool = Field(default=False, description="OGM dependencies linked flag")
    upstream_update_dependencies: list[TableUpdateNode] | None = Field(
        None,
        description="Optional serialized upstream update dependencies.",
    )
    all_dependencies_update_priority: list[dict[str, Any]] | None = Field(
        None,
        description="Optional serialized dependency priority payloads.",
    )

    @field_validator("build_configuration", mode="before")
    @classmethod
    def _require_canonical_build_configuration(cls, value: Any) -> Any:
        from metatables.updaters.configuration import (
            validate_canonical_configuration,
        )

        validate_canonical_configuration(value)
        return value

    def _public_uid(self) -> str:
        return _require_public_uid(self, self.__class__.__name__)


class TimeIndexTableUpdate(TableUpdateNode, _MetaTablesBaseObjectOrm):
    ROOT_URL: ClassVar[str | None] = None
    model_config = ConfigDict(extra="forbid")
    FILTERSET_FIELDS: ClassVar[dict[str, list[str]]] = {
        "uid": ["in", "exact"],
        "update_hash": ["exact"],
        "output_table__uid": ["exact", "in"],
        "output_table__data_source__uid": ["exact", "in"],
        "output_table__namespace": ["contains", "in", "isnull"],
    }
    FILTER_VALUE_NORMALIZERS: ClassVar[dict[str, str]] = {
        "uid": "uid",
        "uid__in": "uid",
        "output_table__uid": "uid",
        "output_table__uid__in": "uid",
        "output_table__data_source__uid": "uid",
        "output_table__data_source__uid__in": "uid",
    }
    READ_QUERY_PARAMS: ClassVar[dict[str, str]] = {
        "include_relations_detail": "bool",
    }
    READ_QUERY_PARAM_DESCRIPTIONS: ClassVar[dict[str, str]] = {
        "include_relations_detail": (
            "Expand related objects in the serializer response. "
            "This changes response detail only and does not change which rows are returned."
        ),
    }

    NODE_TYPE: ClassVar[str] = "time_index_table_update"

    output_table: str | UUID | TimeIndexMetaTable
    labels: list[str] = Field(
        default_factory=list,
        description=(
            "Catalog labels  "
            "These are helpers for grouping and discovery only and do not change runtime behavior or functionality."
        ),
    )
    description: str | None = Field(None, description="Optional HTML description")
    table_updater_source_code_git_hash: str | None = None
    table_updater_source_code: str | None = None
    update_details: TimeIndexTableUpdateDetails | None = None

    @property
    def data_source_uid(self):
        if isinstance(self.output_table, str | UUID):
            return None
        data_source = self.output_table.data_source
        if isinstance(data_source, str):
            return data_source
        if isinstance(data_source, dict):
            return data_source.get("uid")
        return getattr(data_source, "uid", None)

    @classmethod
    @pin_api_endpoint
    def get_or_create(cls, **kwargs):
        if "current_code_repository_branch_uid" in kwargs:
            raise ValueError(
                "current_code_repository_branch_uid is SDK-controlled and cannot be supplied by the caller."
            )
        from metatables.updaters.configuration import (
            reject_legacy_configuration,
            validate_canonical_configuration,
        )

        reject_legacy_configuration(kwargs)
        required_fields = {"update_hash", "output_table_uid", "build_configuration"}
        missing_fields = sorted(required_fields.difference(kwargs))
        if missing_fields:
            raise ValueError(
                "TimeIndexTableUpdate.get_or_create requires canonical fields: "
                f"{', '.join(missing_fields)}."
            )
        if "output_table" in kwargs:
            raise ValueError(
                "TimeIndexTableUpdate.get_or_create accepts output_table_uid, not output_table."
            )
        for field_name in ("update_hash", "output_table_uid"):
            if kwargs[field_name] in (None, ""):
                raise ValueError(
                    f"TimeIndexTableUpdate.get_or_create requires a non-empty {field_name}."
                )
        validate_canonical_configuration(kwargs["build_configuration"])

        url = cls.get_object_url() + "/get-or-create/"
        kwargs = serialize_to_json(kwargs)
        payload = {"json": kwargs}
        s = cls.build_session()
        r = base.make_request(s=s, loaders=cls.LOADERS, r_type="POST", url=url, payload=payload)
        if r.status_code not in [200, 201]:
            raise_for_response(r)

        data = r.json()

        return cls(**data)

    @pin_api_endpoint
    def get_logs(self, *, level=None, event=None, start_time=None, end_time=None, limit=50, cursor=None):
        """Read a bounded page of logs. A hosted run's lines come from the platform, read with
        this process's own access to the Job run (ADR 0035)."""
        return _resource_logs(self, dict(level=level, event=event, start_time=start_time,
            end_time=end_time, limit=limit, cursor=cursor))

    @pin_api_endpoint
    def set_start_of_execution(self, **kwargs):
        s = self.build_session()
        base_url = self.get_object_url()
        payload = {"json": kwargs}
        url = f"{base_url}/{self._public_uid()}/set-start-of-execution/"
        r = base.make_request(
            s=s, loaders=self.LOADERS, r_type="PATCH", url=url, payload=payload, accept_gzip=True
        )
        if r.status_code == 409:
            try:
                body = r.json()
            except ValueError:
                body = None
            detail = body.get("detail") if isinstance(body, Mapping) else None
            if isinstance(detail, Mapping) and detail.get("code") == UpdateExecutionActiveError.code:
                raise UpdateExecutionActiveError(
                    str(detail.get("message") or UpdateExecutionActiveError.code),
                    run_uid=detail.get("execution_run_uid"), response=r, payload=body)
        if r.status_code != 201:
            raise Exception(f"Error in request {r.text}")

        result = r.json()
        multi_index_stats = result.get("multi_index_stats") or {}
        global_index_progress = (
            result.get("global_index_progress")
            or multi_index_stats.get("_GLOBAL_")
            or multi_index_stats.get("global_index_progress")
        )
        index_progress = result.get("index_progress") or multi_index_stats.get("index_progress")
        index_min = result.get("index_min") or multi_index_stats.get("index_min")

        table_update_run = TableUpdateRun(
            **result["table_update_run"],
            update_statistics=UpdateStatistics(
                global_index_progress=global_index_progress,
                index_progress=index_progress,
                index_min=index_min,
                multi_index_column_stats=result.get("multi_index_column_stats"),
            ),
            upstream_update_uids=result.get("upstream_update_uids"),
        )
        return table_update_run

    @pin_api_endpoint
    def set_end_of_execution(
        self, table_update_run_uid: str, timeout=None, threaded_request=True, **kwargs
    ):
        s = self.build_session()
        url = self.get_object_url() + f"/{self._public_uid()}/set-end-of-execution/"
        if table_update_run_uid in (None, ""):
            raise ValueError("TableUpdateRun uid is required to end execution.")
        kwargs.update(dict(table_update_run_uid=str(table_update_run_uid)))
        payload = {"json": kwargs}

        def _do_request():
            r = base.make_request(
                s=s,
                loaders=self.LOADERS,
                r_type="PATCH",
                url=url,
                payload=payload,
                time_out=timeout,
            )
            if r.status_code != 200:
                raise Exception("Error in request")
            return r

        if threaded_request:
            # Submit the request to an executor. The returned Future will be non-blocking.
            future = _executor.submit(copy_context().run, _do_request)

            # Optionally, attach a callback to log failures. (Exceptions will also be
            # re-raised when someone calls future.result().)
            def _handle_exception(fut):
                try:
                    fut.result()  # This will re-raise any exception caught in _do_request.
                except Exception as e:
                    logger.exception("set_end_of_execution: request failed: %s", e)

            future.add_done_callback(_handle_exception)
            return future
        else:
            # Synchronous execution that will raise exceptions inline.
            return _do_request()

    @classmethod
    @pin_api_endpoint
    def batch_set_end_of_execution(cls, update_map: dict, timeout=None):
        s = cls.build_session()
        url = f"{cls.get_object_url()}/batch-set-end-of-execution/"
        payload = {"json": {"update_map": update_map}}
        r = base.make_request(
            s=s, loaders=cls.LOADERS, r_type="PATCH", url=url, payload=payload, time_out=timeout
        )
        if r.status_code != 200:
            raise Exception("Error in request ")

    @classmethod
    @pin_api_endpoint
    def set_last_update_index_time(cls, output_table, timeout=None):
        s = cls.build_session()
        output_table_uid = output_table["uid"]
        url = cls.get_object_url() + f"/{output_table_uid}/set-last-update-index-time/"
        r = base.data_request(s=s, loaders=cls.LOADERS, r_type="GET", url=url, time_out=timeout)

        if r.status_code == 404:
            raise TimeIndexedProfileDoesNotExist

        if r.status_code != 200:
            raise Exception(
                f"Failed to update last time index for output table {output_table_uid}: {r.text}"
            )
        return r

    @pin_api_endpoint
    def set_last_update_index_time_from_update_stats(
        self,
        *,
        global_index_progress: dict[str, Any] | None = None,
        index_progress: dict[str, Any] | None = None,
        index_min: dict[str, Any] | None = None,
        multi_index_stats: dict[str, Any] | None = None,
        multi_index_column_stats: dict[str, Any] | None = None,
        timeout=None,
    ) -> TimeIndexTableUpdate:
        s = self.build_session()
        url = (
            self.get_object_url()
            + f"/{self._public_uid()}/set-last-update-index-time-from-update-stats/"
        )

        compressed_b64 = compressed_update_statistics(
            global_index_progress=global_index_progress,
            index_progress=index_progress,
            index_min=index_min,
            multi_index_stats=multi_index_stats,
            multi_index_column_stats=multi_index_column_stats,
        )
        payload = dict(
            json={
                "data": compressed_b64, # compres
            }
        )

        r = base.make_request(
            s=s, loaders=self.LOADERS, payload=payload, r_type="POST", url=url, time_out=timeout
        )

        if r.status_code == 404:
            raise TimeIndexedProfileDoesNotExist

        if r.status_code != 200:
            raise Exception(f"{self.update_hash}{r.text}")
        return TimeIndexTableUpdate(**r.json())

    @classmethod
    @pin_api_endpoint
    def create_table_update_run(cls, *args, **kwargs):
        s = cls.build_session()
        base_url = cls.get_object_url("TableUpdateRun")
        data = serialize_to_json(kwargs)
        payload = {
            "json": data,
        }
        r = base.make_request(
            s=s, loaders=cls.LOADERS, r_type="POST", url=f"{base_url}/", payload=payload
        )
        if r.status_code != 201:
            raise Exception(f"Error in request {r.url} {r.text}")
        return TableUpdateRun(**r.json())

    @pin_api_endpoint
    def get_all_dependencies_update_priority(self, timeout=None) -> pd.DataFrame:
        s = self.build_session()
        url = self.get_object_url() + f"/{self._public_uid()}/get-all-dependencies-update-priority/"
        r = base.make_request(s=s, loaders=self.LOADERS, r_type="GET", url=url, time_out=timeout)
        if r.status_code != 200:
            raise Exception(f"Error in request {r.text}")

        depth_df = pd.DataFrame(r.json())
        if not depth_df.empty:
            if "update_node_uid" not in depth_df.columns:
                raise ValueError("Dependency priority response requires canonical update_node_uid.")

        return depth_df

    @pin_api_endpoint
    def clear_dependencies(self, timeout=None) -> dict[str, Any] | None:
        url = self.get_object_url() + f"/{self._public_uid()}/dependencies/"
        r = base.make_request(
            s=self.build_session(),
            loaders=self.LOADERS,
            r_type="DELETE",
            url=url,
            time_out=timeout,
        )
        if r.status_code not in (200, 204):
            raise_for_response(r)
        if not r.content:
            return None
        return r.json()

    def get_data_between_dates_from_api(self, *args, **kwargs):
        return self.output_table.get_data_between_dates_from_api(*args, **kwargs)

    @classmethod
    @pin_api_endpoint
    def post_data_frame_in_chunks(
        cls,
        serialized_data_frame: pd.DataFrame,
        chunk_size: int = 10_000,
        table_update: TimeIndexTableUpdate = None,
        data_source: str = None,
        index_names: list = None,
        time_index_name: str = "timestamp",
        overwrite: bool = False,
        column_dtypes_map: Mapping[str, Any] | None = None,
        *,
        operation_id: str | None = None,
        retry_failed: bool = False,
        deadline_seconds: float = 60,
        update_statistics: str | None = None,
        on_statistics: Callable[[dict], Any] | None = None,
    ):
        """Upload sequential bounded chunks. Retain operation_id for restart recovery.

        Each chunk commits independently. Errors carry operation_id, chunk_key,
        and completed_chunks; inspect upload_receipt before replaying uncertainty.
        ``update_statistics`` (``compressed_update_statistics``) rides with the last
        chunk, which merges it; ``on_statistics`` receives that chunk's answer, the
        table's statistics after the upload (MetaTables #154).
        """
        from metatables.client.upload import upload_frame
        from metatables.models.encryption import encrypt_frame
        output_table = _hydrated_output_table(table_update)
        serialized_data_frame = encrypt_frame(serialized_data_frame, table=output_table)
        prepare = None
        if column_dtypes_map is not None:
            prepare = lambda frame: prepare_dataframe_for_remote_write(
                frame, column_dtypes_map=column_dtypes_map, time_index_name=time_index_name)
        return upload_frame(cls, serialized_data_frame,
            update_uid=_require_public_uid(table_update, "TimeIndexTableUpdate"),
            chunk_size=chunk_size, overwrite=overwrite, prepare=prepare,
            operation_id=operation_id, retry_failed=retry_failed, deadline_seconds=deadline_seconds,
            update_statistics=update_statistics, on_statistics=on_statistics)

    @pin_api_endpoint
    def upload_receipt(self, chunk_key: str) -> dict:
        """Inspect this caller's retained chunk outcome under current table permissions."""
        response = base.data_request(s=self.build_session(), loaders=self.LOADERS, r_type="GET",
            url=self.get_object_url() + f"/{self._public_uid()}/upload-receipts/{chunk_key}/",
            retry_safe=True)
        if response.status_code != 200:
            raise_for_response(response)
        return response.json()

    @pin_api_endpoint
    def reconcile_upload_receipt(self, chunk_key: str, *, outcome: str, evidence: str) -> dict:
        """Admin-only attestation after verifying applied/not_applied through table reads."""
        response = base.data_request(s=self.build_session(), loaders=self.LOADERS, r_type="POST",
            url=self.get_object_url() + f"/{self._public_uid()}/upload-receipts/{chunk_key}/reconcile/",
            payload={"json": {"outcome": outcome, "evidence": evidence}})
        if response.status_code != 200:
            raise_for_response(response)
        return response.json()

    @classmethod
    @pin_api_endpoint
    def get_table_updates_and_set_updates(
        cls,
        update_nodes: Sequence[UpdateNodeRef],
        update_details_kwargs: Mapping[str, Any],
        update_priority_dict: Mapping[str, int] | None,
    ):
        """
        {'local_hash_id__in': [{'update_hash': 'equitybarstest_97018e7280c1bad321b3f4153cc7e986', 'data_source_uid': '...'},
        :param local_hash_id__in:
        :param update_details_kwargs:
        :param update_priority_dict:
        :return:
        """
        base_url = cls.get_object_url()
        s = cls.build_session()
        payload = {
            "json": dict(
                update_nodes=list(update_nodes),
                update_details_kwargs=update_details_kwargs,
                update_priority_dict=update_priority_dict,
            )
        }
        url = f"{base_url}/get-table-updates-and-set-updates/"
        r = base.make_request(s=s, loaders=cls.LOADERS, r_type="POST", url=url, payload=payload)
        if r.status_code != 200:
            raise Exception(f"Error in request {r.text}")
        response_json = r.json()
        time_indexed_profile_map = {
            str(k): TimeIndexedProfile(**v) if v is not None else v
            for k, v in response_json["time_indexed_profile_map"].items()
        }
        state_data = {
            str(k): TimeIndexTableUpdateDetails(**v) for k, v in response_json["state_data"].items()
        }
        all_index_stats = {str(k): v for k, v in response_json["all_index_stats"].items()}
        table_updates = [TimeIndexTableUpdate(**v) for v in response_json["table_updates"]]
        return UpdateBatchResponse[
            TimeIndexTableUpdate,
            TimeIndexTableUpdateDetails,
            TimeIndexedProfile,
        ](
            time_indexed_profile_map=time_indexed_profile_map,
            state_data=state_data,
            all_index_stats=all_index_stats,
            table_updates=table_updates,
        )

    @pin_api_endpoint
    def connect_update_dependency(self, upstream_update_uid: str):
        url = self.get_object_url() + f"/{self._public_uid()}/update-dependencies/"
        s = self.build_session()
        payload = dict(
            json={
                "upstream_update_uid": str(upstream_update_uid),
            }
        )
        r = base.make_request(s=s, loaders=self.LOADERS, r_type="POST", url=url, payload=payload)
        if r.status_code != 204:
            raise Exception(f"Error in request {r.text}")

    @pin_api_endpoint
    def connect_table_dependency(self, time_index_meta_table_uid: str, timeout=None):
        url = self.get_object_url() + f"/{self._public_uid()}/table-dependencies/"
        s = self.build_session()
        payload = dict(
            json={
                "time_index_meta_table_uid": str(time_index_meta_table_uid),
            }
        )
        r = base.make_request(
            s=s, loaders=self.LOADERS, r_type="POST", url=url, time_out=timeout, payload=payload
        )
        if r.status_code != 204:
            raise Exception(f"Error in request {r.text}")

    @classmethod
    def _break_pandas_dataframe(
        cls,
        data_frame: pd.DataFrame,
        time_index_name: str | None = None,
        records: Sequence[Any] | None = None,
        *,
        remote_dtypes: bool = True,
        allow_naive_datetime: bool = False,
    ):
        record_column_dtypes_map = record_definitions_to_column_dtypes_map(
            records,
            remote=remote_dtypes,
            allow_naive_datetime=allow_naive_datetime,
        )
        if time_index_name is None:
            time_index_name = data_frame.index.names[0]
            if time_index_name is None:
                time_index_name = "time_index"
                names = [
                    c if i != 0 else time_index_name for i, c in enumerate(data_frame.index.names)
                ]
                data_frame.index.names = names

        time_col_loc = data_frame.index.names.index(time_index_name)
        index_names = data_frame.index.names
        data_frame = data_frame.reset_index()
        data_frame.columns = [str(c) for c in data_frame.columns]
        data_frame = data_frame.rename(columns={data_frame.columns[time_col_loc]: time_index_name})
        column_dtypes_map = pandas_dtypes_to_column_map(
            data_frame.dtypes.to_dict(),
            remote=remote_dtypes,
            allow_naive_datetime=allow_naive_datetime,
        )
        missing_record_columns = [
            column_name
            for column_name in record_column_dtypes_map
            if column_name not in data_frame.columns
        ]
        if missing_record_columns:
            raise ValueError(
                "TimeIndexTableUpdater records declare columns not present in the DataFrame: "
                f"{missing_record_columns}"
            )
        column_dtypes_map.update(record_column_dtypes_map)

        data_frame = data_frame.replace({np.nan: None})

        return data_frame, index_names, column_dtypes_map, time_index_name

    def upsert_data_into_table(
        self,
        data: pd.DataFrame,
        data_source: DataSource,
        overwrite: bool,
        records: Sequence[Any] | None = None,
    ):
        overwrite = True  # ALWAYS OVERWRITE
        if isinstance(self.output_table, str | UUID):
            raise ValueError(
                "TimeIndexTableUpdater writes require output_table to be a bound "
                "TimeIndexMetaTable, not a UID reference."
            )
        if not hasattr(self.output_table, "_require_time_indexed_table_contract"):
            raise ValueError(
                "TimeIndexTableUpdater writes require output_table to expose a complete "
                "TimeIndexMetaTable contract."
            )
        schema_time_index_name, schema_index_names, schema_column_dtypes_map = (
            self.output_table._require_time_indexed_table_contract()
        )


        schema_time_index_name = str(schema_time_index_name)
        schema_index_names = [str(name) for name in schema_index_names]
        data, index_names, column_dtypes_map, time_index_name = self._break_pandas_dataframe(
            data,
            time_index_name=schema_time_index_name,
            records=records,
            remote_dtypes=True,
            allow_naive_datetime=False,
        )
        inferred_index_names = list(index_names)
        index_names = list(schema_index_names)
        if index_names != inferred_index_names:
            raise ValueError(
                "DataFrame index names do not match declared source table "
                f"index_names. DataFrame: {inferred_index_names}; "
                f"declared: {index_names}"
            )
        column_contracts = _column_contracts_from_dtype_map(
            schema_column_dtypes_map,
            index_names=index_names,
            remote=True,
            allow_naive_datetime=False,
        )
        column_dtypes_map = _column_dtype_map_from_contracts(
            column_contracts,
            remote=True,
            allow_naive_datetime=False,
        )
        index_names = list(index_names)
        missing_index_dtypes = [name for name in index_names if name not in column_dtypes_map]
        if missing_index_dtypes:
            raise ValueError(
                "Every index column must exist in the TimeIndexMetaTable column contract. "
                f"Missing: {missing_index_dtypes}"
            )

        # overwrite data origina data frame to release memory
        if not data[time_index_name].is_monotonic_increasing:
            data = data.sort_values(time_index_name)

        duplicates_exist = data.duplicated(subset=index_names).any()
        if duplicates_exist:
            raise Exception(f"Duplicates found in columns: {index_names}")

        index_stats, grouped_dates = get_index_progress_chunk_stats(
            chunk_df=data, index_names=index_names, time_index_name=time_index_name
        )
        index_min_max_stats = combine_index_min_max_stats(
            index_min=index_stats["index_min"],
            index_progress=index_stats["index_progress"],
        )
        multi_index_column_stats = {}
        column_names = [c for c in data.columns if c not in index_names]
        for c in column_names:
            multi_index_column_stats[c] = index_min_max_stats
        answered = []
        data_source.insert_data_into_table(
            serialized_data_frame=data,
            table_update=self,
            overwrite=overwrite,
            time_index_name=time_index_name,
            index_names=index_names,
            grouped_dates=grouped_dates,
            column_dtypes_map=column_dtypes_map,
            update_statistics=compressed_update_statistics(
                global_index_progress=index_stats["_GLOBAL_"],
                index_progress=index_stats["index_progress"],
                index_min=index_stats["index_min"],
                multi_index_column_stats=multi_index_column_stats,
            ),
            on_statistics=answered.append,
        )
        # The last chunk merged this progress and answered the table's statistics
        # (MetaTables #154); a replayed receipt answers none.
        return update_statistics_from_payload(answered[-1]) if answered else None


class BaseUpdateDetails:
    active_update: bool = Field(default=False, description="Flag to indicate if update is active")
    update_pid: int = Field(default=0, description="Process ID of the update")
    error_on_last_update: bool = Field(
        default=False, description="Flag to indicate if there was an error in the last update"
    )
    last_update: datetime.datetime | None = Field(None, description="Timestamp of the last update")
    update_statistics: dict[str, Any] | None = Field(
        None, description="JSON field for update statistics"
    )
    active_update_status: str = Field(
        default="Q", max_length=20, description="Current update status"
    )
    update_priority: int = Field(default=0, description="Priority level of the update")
    last_updated_by_user_uid: str | None = Field(
        None, description="UID reference to the user that last updated this record"
    )


class TimeIndexTableUpdateDetails(BaseUpdateDetails, BasePydanticModel, _MetaTablesBaseObjectOrm):
    ROOT_URL: ClassVar[str | None] = None
    table_update_uid: str | None = Field(
        None, description="Public uid of the related TimeIndexTableUpdate"
    )

    @classmethod
    @pin_api_endpoint
    def patch_for_table_update_uid(
        cls,
        table_update_uid: str,
        *,
        timeout: int | None = None,
        **kwargs,
    ) -> TimeIndexTableUpdateDetails:
        if table_update_uid in (None, ""):
            raise ValueError("TimeIndexTableUpdate uid is required to patch update details.")

        payload = {"json": serialize_to_json(kwargs)}
        r = base.make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="PATCH",
            url=f"{cls.get_object_url()}/{table_update_uid}/",
            payload=payload,
            time_out=timeout,
        )
        if r.status_code != 200:
            raise_for_response(r, payload=payload)
        return cls(**r.json())

    @staticmethod
    def _parse_parameters_filter(parameters):
        for key, value in parameters.items():
            if "__in" in key:
                assert isinstance(value, list)
                parameters[key] = ",".join(value)
        return parameters


def _resource_logs(resource, query):
    """A page of logs: local files through the API, a hosted run's from the platform.

    The API holds a local runtime's log files and returns their rows. For a hosted run
    it returns the run's Job run, and this process reads the lines from the platform
    with its own access (ADR 0035).
    """
    from metatables.client import platform_logs
    from metatables.contracts.log import LogPage
    uid = str(UUID(str(resource.uid)))
    scope = f"{type(resource).__name__}:{uid}"
    if platform_logs.is_platform_cursor(query.get("cursor")):
        return platform_logs.continue_platform_logs(scope, query)
    response = base.make_request(s=resource.build_session(), loaders=resource.LOADERS,
        r_type="GET", url=f"{resource.get_object_url()}/{uid}/logs/",
        payload={"params": {key: value for key, value in query.items() if value is not None}})
    if response.status_code != 200:
        raise_for_response(response)
    page = LogPage.model_validate(response.json())
    return platform_logs.read_platform_logs(scope, page, query) if page.job_run_uids else page


class _TableUpdateRunFields:
    # The invocation this execution is a node of (ADR 0031); none for imported history.
    invocation_uid: str | None = None
    graph_availability: str = "unavailable"
    outcome: str | None = None
    log_capture: dict | None = None
    uid: str | None = Field(None, description="Public uid of this table update run")
    update_time_start: datetime.datetime
    update_time_end: datetime.datetime | None = None
    error_on_update: bool = False
    execution_uid: str | None = Field(
        default=None, max_length=255,
        description="The runner's execution UUID, shared by every node of one execution")
    trace_id: str | None = Field(
        default=None, max_length=32,
        description="The platform trace of the request that started the run; none outside a trace")
    updated_by_user_uid: str | None = Field(
        None, description="UID reference to the user that updated this record"
    )
    # extra fields for local control
    update_statistics: BaseUpdateStatistics | None = None
    upstream_update_uids: list[str] | None = Field(
        None,
        description=(
            "Uids of the update's direct upstream dependencies, as set-start-of-execution "
            "reports them. The backend reads them off the update node's "
            "`upstream_update_dependencies` edges, which the time-index table updater hard "
            "cut renamed from `downstream_direct_dependencies`; this field carries that "
            "canonical name rather than the pre-cut one."
        ),
    )


class TableUpdateRun(_TableUpdateRunFields, BasePydanticModel, _MetaTablesBaseObjectOrm):
    @pin_api_endpoint
    def get_graph(self) -> dict:
        """Read this attempt's saved invocation graph under current table grants."""
        url = f"{self.get_object_url()}/{UUID(str(self.uid))}/graph/"
        response = base.make_request(s=self.build_session(), loaders=self.LOADERS, r_type="GET", url=url)
        if response.status_code != 200:
            raise_for_response(response)
        return response.json()

    @classmethod
    @pin_api_endpoint
    def list_invocations(cls, **filters) -> dict:
        """One page of invocations, newest first, each with its heads (ADR 0031).

        Filters: ``head_update_uid``, ``outcome``, ``start_time``, ``end_time``,
        ``limit`` and ``offset``.
        """
        response = base.make_request(
            s=cls.build_session(), loaders=cls.LOADERS, r_type="GET",
            url=f"{cls.get_object_url('UpdateInvocation')}/",
            payload={"params": {key: value for key, value in filters.items() if value is not None}})
        if response.status_code != 200:
            raise_for_response(response)
        return response.json()

    @classmethod
    @pin_api_endpoint
    def get_invocation_graph(cls, invocation_uid: str) -> dict:
        """Read an invocation's whole saved graph, with no run selected."""
        url = f"{cls.get_object_url('UpdateInvocation')}/{UUID(str(invocation_uid))}/graph/"
        response = base.make_request(s=cls.build_session(), loaders=cls.LOADERS, r_type="GET", url=url)
        if response.status_code != 200:
            raise_for_response(response)
        return response.json()

    @classmethod
    @pin_api_endpoint
    def open_invocation(cls, *, invocation_uid: str, graph_plan: dict, execution_uid: str,
                        job_run_uid: str | None = None, node_runner_user_uid: str | None = None) -> dict:
        """Open an invocation from a plan and start no node (ADR 0032).

        For a run whose nodes are started by other processes: ``node_runner_user_uid``
        names the one other user that may start them. The caller chooses
        ``invocation_uid``, so a repeated request opens nothing twice.
        """
        response = base.make_request(
            s=cls.build_session(), loaders=cls.LOADERS, r_type="POST",
            url=f"{cls.get_object_url('UpdateInvocation')}/",
            payload={"json": {"invocation_uid": str(invocation_uid), "graph_plan": graph_plan,
                              "execution_uid": execution_uid, "job_run_uid": job_run_uid,
                              "node_runner_user_uid": node_runner_user_uid}})
        if response.status_code != 201:
            raise_for_response(response)
        return response.json()

    @classmethod
    @pin_api_endpoint
    def close_invocation(cls, invocation_uid: str) -> dict:
        """End an invocation whose runner stopped with nodes left that will not run."""
        url = f"{cls.get_object_url('UpdateInvocation')}/{UUID(str(invocation_uid))}/close/"
        response = base.make_request(s=cls.build_session(), loaders=cls.LOADERS, r_type="PATCH", url=url)
        if response.status_code != 200:
            raise_for_response(response)
        return response.json()

    @pin_api_endpoint
    def get_logs(self, *, level=None, event=None, start_time=None, end_time=None, limit=50, cursor=None):
        """Read a bounded page of logs. A hosted run's lines come from the platform, read with
        this process's own access to the Job run (ADR 0035)."""
        return _resource_logs(self, dict(level=level, event=event, start_time=start_time,
            end_time=end_time, limit=limit, cursor=cursor))

    ROOT_URL: ClassVar[str | None] = None
    table_update_uid: str | None = Field(
        None, description="Public uid of the related TimeIndexTableUpdate"
    )
    last_time_index_value: datetime.datetime | None = None


class UpdateBatchResponse[UpdateT, UpdateDetailsT, TimeIndexedProfileT](BaseModel):
    model_config = ConfigDict(extra="forbid")

    time_indexed_profile_map: dict[str, TimeIndexedProfileT | None]
    state_data: dict[str, UpdateDetailsT]
    all_index_stats: dict[str, Any]
    table_updates: list[UpdateT]


TimeIndexTableUpdateDetails.model_rebuild()
TimeIndexTableUpdate.model_rebuild()
