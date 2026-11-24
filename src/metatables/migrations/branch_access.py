"""A migration provider's declaration of its branch's roles (ADR 0029).

Every way of making a provider reads ``branch_access`` here: ``AlembicMetaTableMigration``
itself, ``build_metatable_migration_provider`` through it, and the scaffold before it writes
the provider. They accept and refuse the same values, and refuse them before anything is
sent or written.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import get_args

from metatables.models.namespace import Role

OWNER_ROLE = "owner"
# Every role but owner: a branch's workloads never manage access (ADR 0029). Derived from
# the client's role type, so a new role is declarable without a change here.
BRANCH_DECLARABLE_ROLES: tuple[str, ...] = tuple(role for role in get_args(Role) if role != OWNER_ROLE)
NAMESPACE_NAME_MAX_LENGTH = 255


def normalize_branch_access(value: Mapping[str, str] | None) -> dict[str, str] | None:
    """Namespace name to role, with each name as the API reads it; None declares nothing.

    Names are trimmed and case-folded as the API does, so two spellings of one namespace
    are one entry. ``owner``, an unknown role and one namespace with two roles are refused.
    An empty mapping is a declaration too: it removes every role the branch declared.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TypeError("branch_access must map namespace names to roles.")
    roles: dict[str, str] = {}
    for name, role in value.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("branch_access keys must be namespace names.")
        key = name.strip().casefold()
        if len(key) > NAMESPACE_NAME_MAX_LENGTH:
            raise ValueError(f"Namespace name {name!r} exceeds {NAMESPACE_NAME_MAX_LENGTH} characters.")
        if role not in BRANCH_DECLARABLE_ROLES:
            raise ValueError(
                f"branch_access gives namespace {name!r} the role {role!r}; a branch is declared "
                f"one of {', '.join(BRANCH_DECLARABLE_ROLES)}, never owner.")
        if roles.get(key, role) != role:
            raise ValueError(f"branch_access declares namespace {key!r} twice with different roles.")
        roles[key] = role
    return dict(sorted(roles.items()))


def parse_branch_access_options(options: Sequence[str] | None) -> dict[str, str] | None:
    """Command-line ``NAMESPACE=ROLE`` values as a ``branch_access`` mapping; none gives None."""
    if not options:
        return None
    roles: dict[str, str] = {}
    for option in options:
        name, separator, role = option.rpartition("=")
        if not separator:
            raise ValueError(f"--branch-access takes NAMESPACE=ROLE, got {option!r}.")
        for key, value in (normalize_branch_access({name: role.strip()}) or {}).items():
            if roles.get(key, value) != value:
                raise ValueError(f"--branch-access gives namespace {key!r} two different roles.")
            roles[key] = value
    return dict(sorted(roles.items()))
