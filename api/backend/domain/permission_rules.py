"""Inputs and decisions for application-owned MetaTable object grants.

The HTTP boundary derives identity from a verified hosted caller assertion or
the authenticated local SDK session. Team membership and administration facts are platform-owned; grants are local.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class TrustedActorFacts:
    user_uid: UUID
    user_active: bool
    active_team_uids: frozenset[UUID]
    is_admin: bool = False
