"""Inputs and decisions for application-owned MetaTable object grants.

The HTTP boundary derives identity from a verified hosted caller assertion or
the authenticated local SDK session. Application grants and Team authorization
facts come from this application's own state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID


@dataclass(frozen=True)
class TrustedActorFacts:
    user_uid: UUID
    organization_uid: UUID
    environment_uid: UUID
    user_active: bool
    active_team_uids: frozenset[UUID]
    scope_kind: Literal["platform_environment", "local_workspace"] = "platform_environment"
