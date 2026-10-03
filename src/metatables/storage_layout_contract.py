"""Storage-layout naming rules shared by the client and the API."""

import re
from typing import Sequence

POSTGRESQL_IDENTIFIER_MAX_LENGTH = 63
POSTGRESQL_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
SECONDARY_INDEX_PHYSICAL_SUFFIX = "_idx"


def default_secondary_index_name(identity_dimensions: Sequence[str]) -> str:
    return "_".join(identity_dimensions)


def derived_secondary_index_name_error(identity_dimensions: Sequence[str]) -> str | None:
    """Explain why the default name is unusable; derived names are never shortened."""
    name = default_secondary_index_name(identity_dimensions)
    if not identity_dimensions or POSTGRESQL_IDENTIFIER_RE.match(name):
        return None
    return (
        f"The default secondary index name {name!r} ({len(name)} characters) is derived "
        f"by joining identity_dimensions {list(identity_dimensions)!r} and is not a valid "
        f"PostgreSQL identifier of at most {POSTGRESQL_IDENTIFIER_MAX_LENGTH} characters. "
        "MetaTables does not shorten derived names. Declare an explicit storage_layout "
        "(__storage_layout__ on a PlatformTimeIndexMetaTable model) whose secondary index "
        "has a valid name."
    )
