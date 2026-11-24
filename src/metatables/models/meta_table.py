"""The MetaTable resource."""

from __future__ import annotations

import datetime
import json
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, Literal
from uuid import UUID

from mainsequence.client.base import BasePydanticModel, LabelableObjectMixin
from mainsequence.client.exceptions import ConflictError, raise_for_response
from mainsequence.client.utils import serialize_to_json
from mainsequence.client.value_sets import OpenValueSet
from pydantic import ConfigDict, Field, model_validator

from metatables.client.endpoint import pin_api_endpoint, resolve_api_endpoint
from metatables.models import base
from metatables.models.base import (
    MetaTableTransactionGuardError,
    _MetaTablesBaseObjectOrm,
    _payload_json,
    _payload_json_sequence,
)
from metatables.models.data_source import DataSource
from metatables.models.impact import (
    MetaTableCascadeDeleteRequest,
    MetaTableCascadeDeleteResponse,
    MetaTableImpact,
    MetaTableImpactAction,
)
from metatables.models.namespace import MetaTableNamespaceRef, _AccessRoles
from metatables.models.payloads import (
    ManagedMetaTableCollectionCreateRow,
    ManagedMetaTableFinalizeRequest,
    ManagedMetaTableFinalizeResponse,
    MetaTableColumnPayload,
    MetaTableCompiledSQLOperation,
    MetaTableCompiledSQLTransaction,
    MetaTableForeignKeyPayload,
    MetaTableIndexPayload,
    MetaTableManagementMode,
    MetaTableMigrationConnection,
    MetaTableMigrationConnectionRequest,
    MetaTableRegistrationRequest,
    MetaTableSchemaManagementMode,
    MetaTableValidateContractRequest,
)

if TYPE_CHECKING:
    from metatables.models.search import TableSearchResult


class MetaTable(
    _AccessRoles, BasePydanticModel, LabelableObjectMixin, _MetaTablesBaseObjectOrm,
):
    _request_detail_action = pin_api_endpoint(LabelableObjectMixin._request_detail_action)

    @classmethod
    def _access_base_url(cls) -> str:
        return MetaTable.get_object_url().rstrip("/")

    ROOT_URL: ClassVar[str | None] = None
    ENDPOINT: ClassVar[str] = "meta-tables"
    COLLECTION_CREATE_ROW_MODEL: ClassVar[type[ManagedMetaTableCollectionCreateRow]] = (
        ManagedMetaTableCollectionCreateRow
    )
    FILTERSET_FIELDS: ClassVar[dict[str, list[str]]] = {
        "identifier": ["in", "exact", "contains"],
        "uid": ["in", "exact"],
        "data_source__uid": ["in", "exact"],
        "namespace": ["exact", "contains", "in", "isnull"],
        "management_mode": ["exact", "in"],
        "provisioning_status": ["exact", "in"],
        "schema_management_mode": ["exact", "in"],
        "migration_provider_key": ["exact", "in"],
        "physical_schema": ["exact", "in"],
        "physical_table_name": ["exact", "contains", "in"],
        "labels": ["exact", "in", "contains"],
    }
    FILTER_VALUE_NORMALIZERS: ClassVar[dict[str, str]] = {
        "uid": "str",
        "uid__in": "str",
        "data_source__uid": "uid",
        "data_source__uid__in": "uid",
        "physical_schema": "str",
        "physical_schema__in": "str",
        "labels": "str",
        "labels__in": "str",
        "labels__contains": "str",
    }
    DESTROY_QUERY_PARAMS: ClassVar[dict[str, str]] = {
        "full_delete_selected": "bool",
        "full_delete_downstream_tables": "bool",
        "delete_with_no_table": "bool",
        "override_protection": "bool",
    }
    DESTROY_QUERY_PARAM_DESCRIPTIONS: ClassVar[dict[str, str]] = {
        "full_delete_selected": "Fully delete the selected table metadata row.",
        "full_delete_downstream_tables": (
            "Delete downstream table metadata dependencies starting from the selected row."
        ),
        "delete_with_no_table": (
            "Scan table metadata rows and fully delete records whose backing database table "
            "does not exist."
        ),
        "override_protection": (
            "Compatibility flag; ordinary deletion does not bypass table protection."
        ),
    }

    uid: str | None = Field(None, description="Public uid of this MetaTable.")
    data_source: DataSource | None = None
    data_source_uid: str | None = None
    identifier: str | None = Field(
        default=None,
        description=(
            "Optional logical MetaTable identifier. Non-empty values are "
            "unique per catalog. Provider reconciliation uses physical identity."
        ),
    )
    namespaces: list[MetaTableNamespaceRef] = Field(
        default_factory=list,
        description="Every namespace the table is in, each with who put it there (ADR 0028).",
    )
    description: str | None = None
    labels: list[str] = Field(default_factory=list)
    management_mode: OpenValueSet[MetaTableManagementMode]
    provisioning_status: OpenValueSet[Literal["reserved", "active"]] = "active"
    schema_management_mode: OpenValueSet[MetaTableSchemaManagementMode] = "backend_managed"
    schema_management: dict[str, Any] = Field(default_factory=dict)
    migration_package: str | None = None
    migration_namespace: str | None = None
    migration_provider_key: str | None = None
    alembic_version_meta_table_uid: str | None = None
    alembic_revision: str | None = None
    physical_schema: str | None = None
    physical_table_name: str
    table_contract: dict[str, Any] = Field(default_factory=dict)
    contract_version: str = "relational-table.v1"
    table_kind: str | None = None
    time_indexed: bool | None = None
    introspection_snapshot: dict[str, Any] = Field(default_factory=dict)
    protect_from_deletion: bool = False
    columns: list[MetaTableColumnPayload] = Field(default_factory=list)
    indexes_meta: list[MetaTableIndexPayload] = Field(default_factory=list)
    foreign_keys: list[MetaTableForeignKeyPayload] = Field(default_factory=list)
    incoming_fks: list[MetaTableForeignKeyPayload] = Field(default_factory=list)
    creation_date: datetime.datetime | None = None
    created_by_user_uid: str | None = None
    registration: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(populate_by_name=True)

    @classmethod
    def _sdk_owned_create_context(cls, operation: str) -> dict[str, str]:
        # MetaTable collection creation has its own managed code_repository_context contract.
        return {}

    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_storage_hash(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            data = dict(value)
            data.pop("storage_hash", None)
            return data
        return value

    def _public_uid(self) -> str:
        if self.uid in (None, ""):
            raise ValueError("MetaTable must have a uid before calling this endpoint.")
        return str(self.uid)

    @pin_api_endpoint
    def issue_migration_connection(
        self,
        request: MetaTableMigrationConnectionRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> MetaTableMigrationConnection:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        payload = request if request is not None else MetaTableMigrationConnectionRequest(**kwargs)
        if isinstance(payload, Mapping):
            payload = MetaTableMigrationConnectionRequest(**payload)
        payload = base._with_current_metatable_code_repository_context(payload)
        response = self._post_detail_action(
            "migration-connection",
            payload,
            timeout=timeout,
        )
        connection = MetaTableMigrationConnection(**response)
        connection._api_endpoint = resolve_api_endpoint()
        return connection

    @classmethod
    def _deserialize_search_response(cls, data: Any):
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            hydrated = dict(data)
            hydrated["results"] = [cls(**item) for item in hydrated["results"]]
            return hydrated

        if isinstance(data, list):
            return [cls(**item) for item in data]

        if isinstance(data, dict):
            return cls(**data)

        return data

    @classmethod
    @pin_api_endpoint
    def _post_action(
        cls,
        action_name: str,
        payload: Mapping[str, Any] | BasePydanticModel,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        expected_statuses: tuple[int, ...] = (200,),
        on_status: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{cls.get_object_url().rstrip('/')}/{action_name.strip('/')}/"
        if on_status is not None:
            on_status(f"Serializing POST {url} payload...")
        payload_json = _payload_json(payload)
        if on_status is not None:
            payload_size = len(json.dumps(payload_json, default=str))
            on_status(f"Serialized POST {url} payload bytes={payload_size}.")
        request_payload = {"json": payload_json}
        if on_status is not None:
            on_status(f"Building API session for POST {url}...")
        session = cls.build_session()
        if on_status is not None:
            on_status(f"Sending HTTP POST {url}...")
        request = base.data_request if action_name.strip("/").split("/")[-1] in {"read", "run-query", "execute-operation", "execute-transaction"} else base.make_request
        response = request(
            s=session,
            loaders=cls.LOADERS,
            r_type="POST",
            url=url,
            payload=request_payload,
            time_out=timeout,
            **({"retry_safe": True} if action_name.strip("/").endswith("/read") else {}),
        )
        if on_status is not None:
            on_status(f"Received HTTP {response.status_code} from POST {url}.")
        if response.status_code not in expected_statuses:
            raise_for_response(response, payload=request_payload)
        return response.json()

    @classmethod
    def filter_by_body(
        cls,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **filters: Any,
    ) -> list[MetaTable]:
        operation = f"{cls.__name__}.filter_by_body"
        cls._reject_sdk_context_overrides(filters, operation=operation)
        response_json = cls._post_action(
            "filter",
            {**filters, **cls._sdk_owned_query_context(operation)},
            timeout=timeout,
            expected_statuses=(200,),
        )
        if isinstance(response_json, dict) and isinstance(
            response_json.get("results"),
            list,
        ):
            return [cls(**item) for item in response_json["results"]]
        if isinstance(response_json, list):
            return [cls(**item) for item in response_json]
        raise TypeError("MetaTable.filter_by_body expected a list or paginated response.")

    @pin_api_endpoint
    def _post_detail_action(
        self,
        action_name: str,
        payload: Mapping[str, Any] | BasePydanticModel | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        url = f"{type(self).get_object_url().rstrip('/')}/{self._public_uid()}/{action_name.strip('/')}/"
        if payload is None:
            payload_json: dict[str, Any] = {}
        else:
            payload_json = _payload_json(payload)
        request_payload = {"json": payload_json}
        response = base.make_request(
            s=type(self).build_session(),
            loaders=type(self).LOADERS,
            r_type="POST",
            url=url,
            payload=request_payload,
            time_out=timeout,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=request_payload)
        return response.json()

    @pin_api_endpoint
    def patch(
        self,
        time_out: None | int = None,
        *args,
        **kwargs,
    ):
        url = f"{type(self).get_object_url().rstrip('/')}/{self._public_uid()}/"
        operation = f"{type(self).__name__}.patch"
        type(self)._reject_sdk_context_overrides(kwargs, operation=operation)
        payload = {
            "json": serialize_to_json(kwargs),
            "params": type(self)._sdk_owned_query_context(operation),
        }
        response = base.make_request(
            s=type(self).build_session(),
            loaders=type(self).LOADERS,
            r_type="PATCH",
            url=url,
            payload=payload,
            time_out=time_out,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=payload)
        return type(self)(**response.json())

    @property
    def namespace_names(self) -> list[str]:
        """The names of every namespace this table is in (ADR 0028)."""
        return [namespace.name for namespace in self.namespaces]

    @pin_api_endpoint
    def add_to_namespace(self, *names: str, timeout=None) -> dict[str, Any]:
        """Add this table to existing namespaces; it stays in the ones it is already in.

        Needs ``tables.update`` on the table and ``tables.create`` on each namespace
        (``editor`` or ``owner``). Every role on those namespaces then applies to this
        table. A table an application declares gets its namespaces from the code instead:
        list them in ``__metatable_namespaces__`` and run the migration.
        """
        return self._change_namespaces(add=names, timeout=timeout)

    @pin_api_endpoint
    def remove_from_namespace(self, *names: str, timeout=None) -> dict[str, Any]:
        """Remove this table from namespaces; their roles stop applying to it.

        Needs ``tables.create`` on each namespace. The last namespace can be removed only
        when the table has a direct ``owner``.
        """
        return self._change_namespaces(remove=names, timeout=timeout)

    def _change_namespaces(self, *, add=(), remove=(), timeout=None) -> dict[str, Any]:
        document = self._access_request(
            "POST", "namespaces/changes/", body={"add": list(add), "remove": list(remove)}, timeout=timeout)
        self.namespaces = [MetaTableNamespaceRef(**item) for item in document.get("namespaces") or []]
        return document

    @classmethod
    @pin_api_endpoint
    def destroy_by_uid(
        cls,
        uid: str,
        *,
        full_delete_selected: bool = False,
        full_delete_downstream_tables: bool = False,
        delete_with_no_table: bool = False,
        override_protection: bool = False,
        timeout: int | None = None,
    ):
        if uid in (None, ""):
            raise ValueError(f"{cls.__name__} uid is required for deletion.")
        payload = {
            "params": {
                "full_delete_selected": full_delete_selected,
                "full_delete_downstream_tables": full_delete_downstream_tables,
                "delete_with_no_table": delete_with_no_table,
                "override_protection": override_protection,
                **cls._sdk_owned_query_context(f"{cls.__name__}.delete"),
            }
        }
        response = base.make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="DELETE",
            url=f"{cls.get_object_url().rstrip('/')}/{uid}/",
            payload=payload,
            time_out=timeout,
        )
        raise_for_response(response)
        return response.json() if response.content else None

    def delete(
        self,
        *,
        full_delete_selected: bool = False,
        full_delete_downstream_tables: bool = False,
        delete_with_no_table: bool = False,
        override_protection: bool = False,
        timeout: int | None = None,
    ):
        return type(self).destroy_by_uid(
            self._public_uid(),
            timeout=timeout,
            full_delete_selected=full_delete_selected,
            full_delete_downstream_tables=full_delete_downstream_tables,
            delete_with_no_table=delete_with_no_table,
            override_protection=override_protection,
        )

    @classmethod
    @pin_api_endpoint
    def delete_with_cascade_by_uid(
        cls,
        uid: str,
        *,
        confirm_cascade_delete: bool | None = None,
        delete_referencing_meta_tables: bool = True,
        delete_referencing_time_index_meta_tables: bool = True,
        override_schema_management_protection: bool = False,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> MetaTableCascadeDeleteResponse:
        if uid in (None, ""):
            raise ValueError(f"{cls.__name__} uid is required for cascade deletion.")
        request = MetaTableCascadeDeleteRequest(
            confirm_cascade_delete=confirm_cascade_delete,
            delete_referencing_meta_tables=delete_referencing_meta_tables,
            delete_referencing_time_index_meta_tables=(delete_referencing_time_index_meta_tables),
            override_schema_management_protection=override_schema_management_protection,
        )
        operation = f"{cls.__name__}.delete_with_cascade"
        request_payload: dict[str, Any] = {"json": _payload_json(request)}
        query_context = cls._sdk_owned_query_context(operation)
        if query_context:
            request_payload["params"] = query_context
        response = base.make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="POST",
            url=(f"{cls.get_object_url().rstrip('/')}/{uid}/delete-with-cascade/"),
            payload=request_payload,
            time_out=timeout,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=request_payload)
        return MetaTableCascadeDeleteResponse.model_validate(response.json())

    def delete_with_cascade(
        self,
        *,
        confirm_cascade_delete: bool | None = None,
        delete_referencing_meta_tables: bool = True,
        delete_referencing_time_index_meta_tables: bool = True,
        override_schema_management_protection: bool = False,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> MetaTableCascadeDeleteResponse:
        return type(self).delete_with_cascade_by_uid(
            self._public_uid(),
            confirm_cascade_delete=confirm_cascade_delete,
            delete_referencing_meta_tables=delete_referencing_meta_tables,
            delete_referencing_time_index_meta_tables=(delete_referencing_time_index_meta_tables),
            override_schema_management_protection=override_schema_management_protection,
            timeout=timeout,
        )

    @classmethod
    def register(
        cls,
        request: MetaTableRegistrationRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> MetaTable:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        unvalidated_payload = _payload_json(request) if request is not None else dict(kwargs)
        if "code_repository_context" in unvalidated_payload:
            raise ValueError(
                "code_repository_context is SDK-controlled and cannot be supplied by the caller."
            )
        payload = MetaTableRegistrationRequest.model_validate(unvalidated_payload)
        payload = base._with_current_metatable_code_repository_context(payload)
        response_json = cls._post_action(
            "register",
            payload,
            timeout=timeout,
            expected_statuses=(200, 201),
        )
        return cls(**response_json)

    @classmethod
    @pin_api_endpoint
    def bulk_create(
        cls,
        rows: Sequence[Mapping[str, Any] | BasePydanticModel],
        *,
        timeout: int | float | tuple[float, float] | None = None,
        on_status: Callable[[str], Any] | None = None,
    ) -> list[MetaTable]:
        url = f"{cls.get_object_url().rstrip('/')}/"
        if on_status is not None:
            on_status(f"Serializing POST {url} payload...")
        payload_json = _payload_json_sequence(rows)
        _ = [cls.COLLECTION_CREATE_ROW_MODEL.model_validate(row) for row in payload_json]
        payload_json = base._with_current_metatable_code_repository_context_collection(payload_json)
        if on_status is not None:
            payload_size = len(json.dumps(payload_json, default=str))
            on_status(f"Serialized POST {url} payload bytes={payload_size}.")
            on_status(f"Building API session for POST {url}...")
        session = cls.build_session()
        request_payload = {"json": payload_json}
        if on_status is not None:
            on_status(f"Sending HTTP POST {url}...")
        response = base.make_request(
            s=session,
            loaders=cls.LOADERS,
            r_type="POST",
            url=url,
            payload=request_payload,
            time_out=timeout,
        )
        if on_status is not None:
            on_status(f"Received HTTP {response.status_code} from POST {url}.")
        if response.status_code not in (200, 201):
            raise_for_response(response, payload=request_payload)
        response_json = response.json()
        if not isinstance(response_json, list):
            raise TypeError(f"{cls.__name__}.bulk_create expected a list response.")
        return [cls(**item) for item in response_json]

    @classmethod
    def finalize_managed(
        cls,
        request: ManagedMetaTableFinalizeRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        on_status: Callable[[str], Any] | None = None,
        **kwargs: Any,
    ) -> ManagedMetaTableFinalizeResponse:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        payload = request if request is not None else ManagedMetaTableFinalizeRequest(**kwargs)
        if isinstance(payload, Mapping):
            payload = ManagedMetaTableFinalizeRequest(**payload)
        revision_supplied = "alembic_revision" in payload.model_fields_set
        revision = payload.alembic_revision
        payload = _payload_json(base._with_current_metatable_code_repository_context(payload))
        if revision_supplied:
            payload["alembic_revision"] = revision
        response_json = cls._post_action(
            "finalize-managed",
            payload,
            timeout=timeout,
            expected_statuses=(200, 409),
            on_status=on_status,
        )
        return ManagedMetaTableFinalizeResponse(**response_json)

    @classmethod
    def validate_contract(
        cls,
        request: MetaTableValidateContractRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        payload = request if request is not None else MetaTableValidateContractRequest(**kwargs)
        return cls._post_action("validate-contract", payload, timeout=timeout)

    def validate_existing_contract(
        self,
        request: MetaTableValidateContractRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        payload = request if request is not None else MetaTableValidateContractRequest(**kwargs)
        return self._post_detail_action(
            "validate-contract",
            payload,
            timeout=timeout,
        )

    @classmethod
    def import_from_data_source(
        cls,
        data_source_uid: str | UUID,
        *,
        relation_names: list[str] | None = None,
        physical_schema: str | None = None,
        namespace: str | None = None,
        exclude_relation_names: list[str] | None = None,
        include_views: bool = True,
        follow_foreign_keys: bool = True,
        refresh_existing: bool = True,
        dry_run: bool = True,
        strict: bool = True,
        timeout=None,
    ) -> dict[str, Any]:
        """Preview or import external definitions; never change the source database."""
        return MetaTable._post_action(
            "import-from-data-source",
            dict(
                data_source_uid=str(data_source_uid),
                relation_names=relation_names,
                physical_schema=physical_schema,
                namespace=namespace,
                exclude_relation_names=exclude_relation_names or [],
                include_views=include_views,
                follow_foreign_keys=follow_foreign_keys,
                refresh_existing=refresh_existing,
                dry_run=dry_run,
                strict=strict,
            ),
            timeout=timeout,
        )

    def read_rows(
        self,
        *,
        columns: list[str] | None = None,
        filters: list[dict] | None = None,
        order_by: list[dict] | None = None,
        limit: int = 100,
        offset: int = 0,
        statement_timeout_ms: int = 15000,
        timeout=None,
    ) -> dict[str, Any]:
        """Read this granted table/view using structured inputs, including read-only sources.

        Columns encrypted in the application process (ADR 0025) are decrypted when
        this process can read their Secret; ``undecrypted_columns`` names the rest.
        """
        page = MetaTable._post_action(
            f"{self._public_uid()}/read",
            dict(
                columns=columns,
                filters=filters or [],
                order_by=order_by or [],
                limit=limit,
                offset=offset,
                statement_timeout_ms=statement_timeout_ms,
            ),
            timeout=timeout,
        )
        if isinstance(page, dict) and isinstance(page.get("rows"), list) and self.columns:
            from metatables.models.encryption import decrypt_rows
            undecrypted = decrypt_rows(page["rows"], table=self)
            if undecrypted:
                page["undecrypted_columns"] = undecrypted
        return page

    @pin_api_endpoint
    def iter_rows(self, *, columns=None, filters=None, order_by=None, page_size=100,
                  max_rows=None, max_bytes=None, deadline_seconds=None):
        """Yield bounded lists of relation rows; ordering does not imply a snapshot."""
        from metatables.client.transfer import CollectionBudget
        budget = CollectionBudget(max_rows, max_bytes, deadline_seconds)
        offset = 0
        while True:
            budget.check()
            with budget.window():
                page = self.read_rows(columns=columns, filters=filters, order_by=order_by,
                                      limit=page_size, offset=offset)
            rows = page.get("rows", [])
            budget.add(rows)
            if page.get("has_more") and not rows:
                raise ValueError("Server returned a non-progressing page.")
            if rows:
                yield rows
            if not page.get("has_more"):
                break
            offset += len(rows)

    def introspect(
        self,
        *,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        """
        Refresh this MetaTable's physical database shape snapshot.

        This calls the backend ``POST /meta-tables/<uid>/introspect/`` action.
        The backend reads the real physical table through the MetaTable's data
        source, reflects columns, indexes, and constraints, stores that data on
        ``MetaTable.introspection_snapshot``, and returns the full response.

        This method is intended for admin, debugging, and reconciliation
        workflows. Use it when a client needs to inspect what the database
        currently has, diagnose catalog/physical drift, or refresh metadata
        after an out-of-band DDL change. It is not required for normal reads,
        writes, registration, or migration-first application startup.

        Returns:
            Backend response containing ``ok``, ``meta_table_uid``, and
            ``introspection_snapshot``. When the snapshot is an object, this
            instance's ``introspection_snapshot`` attribute is updated in place.
        """
        response_json = self._post_detail_action("introspect", timeout=timeout)
        snapshot = response_json.get("introspection_snapshot")
        if isinstance(snapshot, dict):
            self.introspection_snapshot = snapshot
        return response_json

    @pin_api_endpoint
    def get_impact(
        self,
        *,
        action: MetaTableImpactAction,
        delete_referencing_meta_tables: bool = True,
        delete_referencing_time_index_meta_tables: bool = True,
        override_schema_management_protection: bool = False,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> MetaTableImpact:
        """
        Preview what an action on this table reaches and whether you may run it.

        The API computes the graph from the catalog, foreign-key actions and your
        effective database privileges; nothing changes. ``delete_rows`` and
        ``update_keys`` follow ``CASCADE``, ``SET NULL`` and ``SET DEFAULT`` actions.
        ``drop_table`` previews ``delete_with_cascade`` with the same options, using
        the planner that the confirmed delete runs.

        Returns:
            ``MetaTableImpact`` with ``allowed``, every blocker, and the nodes and
            edges a UI can render. Tables you cannot view appear as opaque
            ``hidden`` nodes.
        """
        url = f"{type(self).get_object_url().rstrip('/')}/{self._public_uid()}/impact/"
        payload = {
            "params": serialize_to_json(
                {
                    "action": action,
                    "delete_referencing_meta_tables": delete_referencing_meta_tables,
                    "delete_referencing_time_index_meta_tables": (
                        delete_referencing_time_index_meta_tables
                    ),
                    "override_schema_management_protection": override_schema_management_protection,
                }
            )
        }
        response = base.make_request(
            s=type(self).build_session(),
            loaders=type(self).LOADERS,
            r_type="GET",
            url=url,
            payload=payload,
            time_out=timeout,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=payload)
        return MetaTableImpact.model_validate(response.json())

    @pin_api_endpoint
    def get_schema_graph(
        self,
        *,
        depth: int = 1,
        include_incoming: bool = False,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        """
        Return the MetaTable foreign-key schema graph rooted at this table.

        The graph is the client API for dependency analysis. Outgoing edges are
        foreign keys declared by this table. When ``include_incoming`` is true,
        the response also includes visible tables that depend on this table.

        Args:
            depth: Relationship traversal depth. The backend clamps this to its
                supported range.
            include_incoming: Include inbound relationships where another
                visible MetaTable has a foreign key targeting this table.
            timeout: Optional request timeout in seconds or ``requests`` timeout
                tuple form.

        Returns:
            A dictionary with ``root_uid``, ``depth``, ``include_incoming``,
            ``nodes``, and ``edges``. Inbound dependencies are edges where
            ``edge["target_uid"] == self.uid``; the dependent table UID is
            ``edge["source_uid"]``.
        """
        url = f"{type(self).get_object_url().rstrip('/')}/{self._public_uid()}/schema-graph/"
        payload = {
            "params": serialize_to_json(
                {
                    "depth": depth,
                    "include_incoming": include_incoming,
                }
            )
        }
        response = base.make_request(
            s=type(self).build_session(),
            loaders=type(self).LOADERS,
            r_type="GET",
            url=url,
            payload=payload,
            time_out=timeout,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=payload)
        return response.json()

    @pin_api_endpoint
    def run_query(
        self,
        sql: str,
        *,
        max_rows: int | None = None,
        statement_timeout_ms: int | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """Run read-only SQL on this table's DataSource under the caller's grants.

        ``max_rows`` and ``statement_timeout_ms`` override the API's defaults
        (1000 rows, 15 s); the API caps them at 10000 rows and 60 s.
        """
        if self.uid is None:
            raise ValueError(f"{type(self).__name__} must have a uid before running a query.")

        sql = str(sql or "").strip()
        if not sql:
            raise ValueError("sql is required.")

        cls = type(self)
        url = f"{cls.get_object_url().rstrip('/')}/run-query/"
        body: dict[str, Any] = {"sql": sql, "data_source_uid": str(self.data_source_uid)}
        limits = {
            name: value
            for name, value in (("max_rows", max_rows), ("statement_timeout_ms", statement_timeout_ms))
            if value is not None
        }
        if limits:
            body["limits"] = limits
        payload = {"json": body}
        response = base.data_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="POST",
            url=url,
            payload=payload,
            time_out=timeout,
        )

        try:
            data = response.json()
        except Exception:
            data = None

        if isinstance(data, dict) and "ok" in data:
            return data

        raise_for_response(response, payload=payload)
        return response.json()

    @classmethod
    @pin_api_endpoint
    def column_search(cls, q: str, **filters):
        q = (q or "").strip()
        if not q:
            raise ValueError("q is required")
        operation = f"{cls.__name__}.column_search"
        cls._reject_sdk_context_overrides(filters, operation=operation)

        payload = {
            "params": serialize_to_json(
                {"q": q, **filters, **cls._sdk_owned_query_context(operation)}
            )
        }
        response = base.make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="GET",
            url=f"{cls.get_object_url().rstrip('/')}/column-search/",
            payload=payload,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=payload)

        return cls._deserialize_search_response(response.json())

    @classmethod
    @pin_api_endpoint
    def search(cls, q: str, *, limit: int = 20, **filters) -> "TableSearchResult":
        """Rank the tables you can read by meaning and columns.

        ``q`` is a short English noun phrase such as ``"bond prices"``. ``filters``
        are the list filters (``namespace``, ``labels__in`` and so on). Each hit
        carries the table, its fused score and the columns whose words matched;
        ``semantic`` is false while the API's embedding model is unavailable.
        """
        from metatables.models.search import TableSearchHit, TableSearchResult

        q = (q or "").strip()
        if not q:
            raise ValueError("q is required")
        operation = f"{cls.__name__}.search"
        cls._reject_sdk_context_overrides(filters, operation=operation)
        payload = {
            "params": serialize_to_json(
                {"q": q, "limit": limit, **filters, **cls._sdk_owned_query_context(operation)}
            )
        }
        response = base.make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="GET",
            url=f"{cls.get_object_url().rstrip('/')}/search/",
            payload=payload,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=payload)
        data = response.json()
        return TableSearchResult(
            q=data["q"],
            semantic=data["semantic"],
            hits=[
                TableSearchHit(
                    table=cls(**item["table"]),
                    score=item["score"],
                    matched_columns=item["matched_columns"],
                )
                for item in data["results"]
            ],
        )

    @classmethod
    def execute_transaction(
        cls,
        transaction: MetaTableCompiledSQLTransaction | Mapping[str, Any],
        *,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        """Run compiled write statements in order in one database transaction.

        The API commits after the last statement and rolls back every statement on
        any error. It returns the last statement's rows in the ``execute_operation``
        response shape. A statement that misses its ``expect_rows`` raises
        ``MetaTableTransactionGuardError`` (HTTP 409); database errors raise
        ``BadRequestError`` (HTTP 400) with ``statement_index`` in their payload.
        PostgreSQL and SQLite DataSources only (ADR 0026).
        """
        payload = (
            transaction
            if isinstance(transaction, MetaTableCompiledSQLTransaction)
            else MetaTableCompiledSQLTransaction(**transaction)
        )
        try:
            return cls._post_action(
                "execute-transaction",
                payload,
                timeout=timeout,
                expected_statuses=(200,),
            )
        except ConflictError as exc:
            body = exc.payload if isinstance(exc.payload, Mapping) else {}
            detail = body.get("detail")
            if not isinstance(detail, Mapping) or detail.get("code") != MetaTableTransactionGuardError.code:
                raise
            raise MetaTableTransactionGuardError(
                str(detail.get("detail") or MetaTableTransactionGuardError.code),
                statement_index=detail.get("statement_index"),
                label=detail.get("label"),
                expect_rows=detail.get("expect_rows"),
                row_count=detail.get("row_count"),
                response=exc.response,
                payload=exc.payload,
            ) from exc

    @classmethod
    def execute_operation(
        cls,
        operation: MetaTableCompiledSQLOperation | Mapping[str, Any],
        *,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        from metatables.client.transfer import CollectionBudget
        budget = CollectionBudget()
        payload = (
            operation
            if isinstance(operation, MetaTableCompiledSQLOperation)
            else MetaTableCompiledSQLOperation(**operation)
        )
        response = cls._post_action(
            "execute-operation",
            payload,
            timeout=timeout,
            expected_statuses=(200,),
        )
        if payload.operation != "select":
            return response

        rows = response.get("rows")
        if not isinstance(rows, list):
            return response

        budget.add(rows)
        requested_max_rows = payload.limits.max_rows
        if len(rows) >= requested_max_rows:
            return response

        pagination = response.get("pagination") or {}
        has_more = bool(pagination.get("has_more"))
        next_offset = pagination.get("next_offset")
        if not has_more or next_offset in (None, ""):
            return response

        accumulated_rows = list(rows)
        last_pagination = pagination
        while (
            has_more
            and next_offset not in (None, "")
            and len(accumulated_rows) < requested_max_rows
        ):
            remaining_rows = requested_max_rows - len(accumulated_rows)
            next_payload = payload.model_copy(deep=True)
            next_payload.limits.offset = int(next_offset)
            next_payload.limits.max_rows = remaining_rows
            page_response = cls._post_action(
                "execute-operation",
                next_payload,
                timeout=timeout,
                expected_statuses=(200,),
            )
            page_rows = page_response.get("rows") or []
            if not isinstance(page_rows, list) or not page_rows:
                last_pagination = page_response.get("pagination") or {}
                break

            budget.add(page_rows[:remaining_rows])
            accumulated_rows.extend(page_rows[:remaining_rows])
            last_pagination = page_response.get("pagination") or {}
            has_more = bool(last_pagination.get("has_more"))
            next_offset = last_pagination.get("next_offset")

        response["rows"] = accumulated_rows
        response["row_count"] = len(accumulated_rows)
        response["max_rows"] = requested_max_rows
        response["truncated"] = bool(last_pagination.get("has_more"))
        response["pagination"] = {
            "limit": requested_max_rows,
            "offset": payload.limits.offset,
            "returned_count": len(accumulated_rows),
            "has_more": bool(last_pagination.get("has_more")),
            "next_offset": last_pagination.get("next_offset"),
        }
        return response


MetaTable.model_rebuild()
