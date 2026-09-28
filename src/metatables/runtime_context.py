"""Effective scope is selected by the API for every MetaTables client."""

from __future__ import annotations

import json
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

SOURCE_HEADER = "X-MetaTables-Git-Source"


def local_source_descriptor() -> dict[str, str]:
    from mainsequence.code_repository_context import validate_git_source_context

    source = validate_git_source_context()
    return {
        name: str(getattr(source, name))
        for name in (
            "repository_root",
            "canonical_repository_identity",
            "repository_branch",
            "repository_ref",
            "commit_sha",
        )
    }


def local_source_header() -> str:
    return json.dumps(local_source_descriptor(), sort_keys=True, separators=(",", ":"))


class RuntimeContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    scope_kind: Literal["local_workspace", "platform_environment"]
    scope_uid: UUID
    organization_uid: UUID
    organization_environment_uid: UUID | None
    git_source: dict[str, str] | None
    dialect: Literal["sqlite", "postgresql"]
    paramstyle: Literal["named", "pyformat"]
    data_source: dict
    default_schema: str
    capabilities: list[str]

    def validate_table(self, table) -> None:
        scope_uid = getattr(table, "scope_uid", None) or getattr(
            table, "organization_environment_uid", None
        )
        scope_kind = getattr(table, "scope_kind", None) or "platform_environment"
        if scope_uid is not None and (str(scope_uid), scope_kind) != (
            str(self.scope_uid),
            self.scope_kind,
        ):
            raise ValueError("MetaTable belongs to another API scope.")


def get_runtime_context() -> RuntimeContext:
    # No global cache: API restarts, source changes, and process forks must never
    # silently reuse a previous effective source or authorization context.
    from mainsequence.client.exceptions import raise_for_response
    from mainsequence.client.utils import make_request

    from metatables.models import _MetaTablesBaseObjectOrm

    class RuntimeResource(_MetaTablesBaseObjectOrm):
        ENDPOINT = "runtime-context/"

    response = make_request(
        s=RuntimeResource.build_session(),
        loaders=RuntimeResource.LOADERS,
        r_type="GET",
        url=RuntimeResource.get_object_url(),
        payload={},
    )
    raise_for_response(response)
    context = RuntimeContext.model_validate(response.json())
    if context.scope_kind == "local_workspace" and context.git_source != local_source_descriptor():
        raise RuntimeError(
            "Local API Git source changed; restart the API and client for this workspace."
        )
    return context
