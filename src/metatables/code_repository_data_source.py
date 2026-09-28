"""MetaTables-specific DataSource resolution from SDK-owned branch context."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mainsequence.code_repository_context import (
    CodeRepositoryBranchContextRequiredError,
    CodeRepositoryContext,
    require_code_repository_branch_context,
)


class CodeRepositoryDataSourceContextRequiredError(CodeRepositoryBranchContextRequiredError):
    """The current branch has no usable MetaTables DataSource."""


def _field(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def require_code_repository_metatables_data_source(
    operation: str,
    *,
    context: CodeRepositoryContext | None = None,
) -> Any:
    """Resolve the branch's DataSource UID through the SDK DataSource adapter.

    The SDK owns the branch identity and generic DataSource HTTP transport. The
    MetaTables package owns this product-specific branch-to-DataSource rule.
    """
    resolved = require_code_repository_branch_context(operation, context=context)
    branch = resolved.code_repository_branch
    source_uid = str(_field(branch, "metatables_data_source_uid") or "").strip()
    if not source_uid:
        raise CodeRepositoryDataSourceContextRequiredError(
            f"{operation} requires CodeRepositoryBranch.metatables_data_source_uid, "
            f"but CodeRepositoryBranch {resolved.code_repository_branch_uid!r} has none configured."
        )

    # Local import avoids a cycle: models.py uses this helper for PodDataSource.
    from metatables.models import DataSource

    source = DataSource.get_by_uid(source_uid)
    if str(_field(source, "uid") or "").strip() != source_uid:
        raise CodeRepositoryDataSourceContextRequiredError(
            f"{operation} received a mismatched CodeRepositoryBranch MetaTables DataSource."
        )
    status = str(_field(source, "status") or "")
    if status != "AVAILABLE":
        raise CodeRepositoryDataSourceContextRequiredError(
            f"{operation} requires an AVAILABLE CodeRepositoryBranch MetaTables DataSource; "
            f"got status {status or 'unknown'!r}."
        )
    return source
