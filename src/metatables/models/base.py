"""The HTTP base class of every resource, its errors, and the request helpers resources share."""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

import requests
from mainsequence.client.base import BaseObjectOrm, BasePydanticModel
from mainsequence.client.exceptions import ConflictError
from mainsequence.client.utils import make_request, serialize_to_json

from metatables.client.endpoint import get_api_url, pin_api_endpoint, resolve_api_endpoint
from metatables.client.transport import (
    api_loaders,
    data_request,
    note_runtime_signal,
    release_session,
)

if TYPE_CHECKING:
    from metatables.models.data_source import DataSource

# Every resource calls the API as `base.make_request` and `base.data_request`, looked up on
# this module at call time, so replacing one here reaches every resource.
__all__ = ["data_request", "make_request"]


class _MetaTablesBaseObjectOrm(BaseObjectOrm):
    """All resources share one API resolver, independent of SDK platform routes."""

    ROOT_URL: ClassVar[str | None] = None
    LOADERS: ClassVar = api_loaders
    get = classmethod(pin_api_endpoint(BaseObjectOrm.get.__func__))
    iter_filter = classmethod(pin_api_endpoint(BaseObjectOrm.iter_filter.__func__))
    create = classmethod(pin_api_endpoint(BaseObjectOrm.create.__func__))
    _patch_by_reference = classmethod(pin_api_endpoint(BaseObjectOrm._patch_by_reference.__func__))
    _destroy_by_reference = classmethod(pin_api_endpoint(BaseObjectOrm._destroy_by_reference.__func__))
    # MetaTables owns its resource routes, including named URL lookups.
    END_POINTS: ClassVar[dict[str, str]] = {
        **BaseObjectOrm.END_POINTS,
        "DataSource": "data-sources",
        "TimeIndexMetaTable": "time-index-meta-tables",
        "TimeIndexTableUpdate": "time-index-table-updates",
        "TimeIndexTableUpdateDetails": "time-index-table-update-details",
        "TableUpdateRun": "table-update-runs",
        "UpdateInvocation": "update-invocations",
    }

    @classmethod
    def build_session(cls):
        token = os.environ.get("METATABLES_LOCAL_TOKEN")
        if token:
            target = urlsplit(cls.get_object_url())
            try:
                loopback = ipaddress.ip_address(target.hostname).is_loopback
            except ValueError:
                loopback = False
            if target.scheme == "http" and loopback:
                # Keep the local secret out of the SDK's shared platform session.
                local_session = requests.Session()
                local_session.headers["X-MetaTables-Local-Token"] = token
                # A refusal drops the kept runtime here too: a local runtime changes at
                # the same address (Settings, a branch switch, a reset).
                local_session.hooks["response"].append(
                    lambda response, *args, **kwargs: note_runtime_signal(response))
                return local_session
        if resolve_api_endpoint().release_uid is not None:
            return release_session()
        return super().build_session()

    @classmethod
    def get_object_url(cls, custom_endpoint_name=None):
        root_url = get_api_url()
        endpoint = getattr(cls, "ENDPOINT", None) if custom_endpoint_name is None else None
        if not endpoint:
            endpoint_name = custom_endpoint_name or cls.class_name()
            try:
                endpoint = cls.END_POINTS[endpoint_name]
            except KeyError as exc:
                raise ValueError(f"MetaTables endpoint mapping missing for {endpoint_name!r}") from exc
        return f"{root_url.rstrip('/')}/{endpoint.lstrip('/')}"


def _strip_client_metadata(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _strip_client_metadata(item) for key, item in value.items() if key != "orm_class"
        }
    if isinstance(value, list):
        return [_strip_client_metadata(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_client_metadata(item) for item in value]
    return value


def _payload_json(payload: Mapping[str, Any] | BasePydanticModel) -> dict[str, Any]:
    if isinstance(payload, BasePydanticModel):
        return _strip_client_metadata(
            payload.model_dump(mode="json", by_alias=True, exclude_none=True)
        )

    def convert(value: Any) -> Any:
        if isinstance(value, BasePydanticModel):
            return _strip_client_metadata(
                value.model_dump(mode="json", by_alias=True, exclude_none=True)
            )
        if isinstance(value, Mapping):
            return {key: convert(item) for key, item in value.items()}
        if isinstance(value, list):
            return [convert(item) for item in value]
        if isinstance(value, tuple):
            return [convert(item) for item in value]
        return value

    return _strip_client_metadata(
        serialize_to_json({key: convert(value) for key, value in dict(payload).items()})
    )


def _payload_json_sequence(
    payloads: Sequence[Mapping[str, Any] | BasePydanticModel],
) -> list[dict[str, Any]]:
    return [_payload_json(payload) for payload in payloads]


class RunPlanDiffersError(ConflictError):
    """The run's plan names other dependencies than the API has registered: HTTP 409
    ``run_plan_differs``. A run that skipped reading them rebuilds them (MetaTables #154).
    """

    code = "run_plan_differs"


class UpdateExecutionActiveError(ConflictError):
    """Another process is running this update: HTTP 409 ``update_execution_active``.

    ``run_uid`` is the run that holds the update's execution, or ``None`` when the
    API recorded none (MetaTables #148).
    """

    code = "update_execution_active"

    def __init__(self, message: str, *, run_uid: str | None, response: Any = None, payload: Any = None):
        super().__init__(message, response=response, payload=payload)
        self.run_uid = run_uid


class MetaTableTransactionGuardError(ConflictError):
    """A statement of ``MetaTable.execute_transaction`` missed its ``expect_rows``.

    The API rolled back every statement of the transaction. It answers HTTP 409
    with code ``compiled_sql_guard_failed``; database errors are HTTP 400
    ``BadRequestError`` instead. ``statement_index`` counts from 0.
    """

    code = "compiled_sql_guard_failed"

    def __init__(
        self,
        message: str,
        *,
        statement_index: int | None,
        label: str | None = None,
        expect_rows: int | str | None = None,
        row_count: int | None = None,
        response: Any = None,
        payload: Any = None,
    ):
        super().__init__(message, response=response, payload=payload)
        self.statement_index = statement_index
        self.label = label
        self.expect_rows = expect_rows
        self.row_count = row_count


class AlreadyExist(Exception):
    pass


class TimeIndexTableUpdateDoesNotExist(Exception):
    pass


class TimeIndexedProfileDoesNotExist(Exception):
    pass


def _require_public_uid(obj: Any, object_name: str) -> str:
    uid = getattr(obj, "uid", None)
    if uid in (None, ""):
        raise ValueError(f"{object_name} must have a uid before calling this endpoint.")
    return str(uid)


def _with_current_metatable_code_repository_context(payload):
    payload_json = _payload_json(payload)
    if "code_repository_context" in payload_json:
        raise ValueError("Code repository context cannot be supplied by the caller.")
    pinned = _operation_data_source.get()
    if pinned is None:
        from metatables.client.runtime_context import get_runtime_context
        effective = get_runtime_context().require_data_source_uid()
    else:
        effective = str(pinned.uid)
    selected = payload_json.get("data_source_uid")
    if selected and str(selected) != effective:
        raise ValueError("Requested DataSource differs from the effective API DataSource.")
    return payload_json


def _with_current_metatable_code_repository_context_collection(payloads):
    return [_with_current_metatable_code_repository_context(payload) for payload in payloads]


# The source one operation selected; the next operation asks the API again.
_operation_data_source: ContextVar[DataSource | None] = ContextVar(
    "metatables_operation_data_source", default=None
)
