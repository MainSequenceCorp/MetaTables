"""Short-lived PostgreSQL migration roles for one granted DataSource.

The caller must first authorize the actor's local MetaTable operation and
select schema names from catalog-validated tables in the same DataSource.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

import psycopg2
from psycopg2 import sql

from api.backend.integrations.postgresql_connection import open_postgresql_connection
from api.backend.integrations.runtime_data_sources import RuntimeDataSource

_ROLE_PART = re.compile(r"[^a-z0-9_]+")
_MAX_IDENTIFIER = 63


class MigrationRoleError(RuntimeError):
    """Secret-safe migration credential failure."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class MigrationRoleOutcomeUnknown(MigrationRoleError):
    """The role transaction may have committed without acknowledgement."""

    def __init__(self):
        super().__init__("migration_role_outcome_unknown")


@dataclass(frozen=True, repr=False)
class MigrationCredential:
    """Ephemeral secret; never persist or log this object."""

    data_source_uid: UUID
    role_name: str
    owner_role_name: str
    password: str
    expires_at: datetime
    database_name: str
    application_name: str


def _role_part(value: object) -> str:
    normalized = _ROLE_PART.sub("_", str(value or "").lower()).strip("_")
    return normalized or "x"


def _role_name(prefix: str, *parts: object) -> str:
    raw = "_".join([prefix, *(_role_part(part) for part in parts)])
    if len(raw) <= _MAX_IDENTIFIER:
        return raw
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    return f"{raw[: _MAX_IDENTIFIER - len(digest) - 1].rstrip('_')}_{digest}"


def _role_exists(cursor: object, role_name: str) -> bool:
    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role_name,))
    return cursor.fetchone() is not None


def _provision_roles(
    *,
    connection: object,
    credential: MigrationCredential,
    runtime_role_name: str,
    schema_names: frozenset[str],
) -> None:
    with connection.cursor() as cursor:
        if not _role_exists(cursor, credential.owner_role_name):
            cursor.execute(
                sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(credential.owner_role_name))
            )
        if _role_exists(cursor, credential.role_name):
            cursor.execute(
                sql.SQL("ALTER ROLE {} LOGIN INHERIT PASSWORD %s VALID UNTIL %s").format(
                    sql.Identifier(credential.role_name)
                ),
                (credential.password, credential.expires_at.isoformat()),
            )
        else:
            cursor.execute(
                sql.SQL("CREATE ROLE {} LOGIN INHERIT PASSWORD %s VALID UNTIL %s").format(
                    sql.Identifier(credential.role_name)
                ),
                (credential.password, credential.expires_at.isoformat()),
            )
        cursor.execute(
            sql.SQL("GRANT {} TO {}").format(
                sql.Identifier(credential.owner_role_name), sql.Identifier(credential.role_name)
            )
        )
        cursor.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(credential.database_name), sql.Identifier(credential.role_name)
            )
        )
        for schema_name in sorted(schema_names):
            cursor.execute(
                sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema_name))
            )
            for granted_role_name in (credential.owner_role_name, credential.role_name):
                cursor.execute(
                    sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(
                        sql.Identifier(schema_name), sql.Identifier(granted_role_name)
                    )
                )
            cursor.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema_name), sql.Identifier(runtime_role_name)
                )
            )
            for creator_role_name in (credential.owner_role_name, credential.role_name):
                cursor.execute(
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} "
                        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}"
                    ).format(
                        sql.Identifier(creator_role_name),
                        sql.Identifier(schema_name),
                        sql.Identifier(runtime_role_name),
                    )
                )
                cursor.execute(
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} "
                        "GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {}"
                    ).format(
                        sql.Identifier(creator_role_name),
                        sql.Identifier(schema_name),
                        sql.Identifier(runtime_role_name),
                    )
                )


def issue_schema_migration_credential(
    *,
    source: RuntimeDataSource,
    actor_user_uid: UUID,
    actor_organization_uid: UUID,
    environment_uid: UUID,
    schema_names: frozenset[str],
    ttl_seconds: int = 900,
    package: str = "package",
    migration_namespace: str = "namespace",
) -> MigrationCredential:
    """Rotate the actor's short-lived login role and return its secret.

    The Source credential must have role/grant authority. PostgreSQL role DDL
    and schema grants commit together; an uncertain commit is reported as such.
    """
    if (
        source.organization_uid != actor_organization_uid
        or source.environment_uid != environment_uid
    ):
        raise MigrationRoleError("data_source_scope_mismatch")
    if not isinstance(actor_user_uid, UUID):
        raise MigrationRoleError("invalid_actor_uid")
    if type(ttl_seconds) is not int:
        raise MigrationRoleError("invalid_ttl")
    if not schema_names or any(not name or "\x00" in name for name in schema_names):
        raise MigrationRoleError("invalid_migration_schemas")
    source.capabilities.require_operation(
        operation="schema_migration_connection",
        access="write",
        capability="supports_schema_migrations",
    )
    source.capabilities.require_capability("supports_postgresql_connection")
    if source.class_type not in {"postgresql", "timescale_db"}:
        raise MigrationRoleError("unsupported_schema_migration_credentials")
    ttl = max(60, min(ttl_seconds, 3600))
    source_part = source.uid.hex
    owner_role_name = _role_name("ms_ds", source_part[:24], "migration_owner")
    role_name = _role_name(
        "ms_mig",
        f"o{actor_organization_uid.hex}",
        f"u{actor_user_uid.hex}",
        source_part,
    )
    application_name = ":".join(
        (
            "mainsequence_alembic",
            _role_part(actor_organization_uid),
            _role_part(actor_user_uid),
            _role_part(package),
            _role_part(migration_namespace),
        )
    )[:_MAX_IDENTIFIER]
    credential = MigrationCredential(
        data_source_uid=source.uid,
        role_name=role_name,
        owner_role_name=owner_role_name,
        password=secrets.token_urlsafe(32),
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl),
        database_name=source.connection.database_name,
        application_name=application_name,
    )
    with open_postgresql_connection(
        source, access="write", operation="schema_migration_connection"
    ) as connection:
        try:
            _provision_roles(
                connection=connection,
                credential=credential,
                runtime_role_name=source.connection.database_user,
                schema_names=schema_names,
            )
        except psycopg2.Error:
            try:
                connection.rollback()
            except psycopg2.Error:
                pass
            raise MigrationRoleError("credential_issuance_not_supported") from None
        try:
            connection.commit()
        except psycopg2.Error:
            raise MigrationRoleOutcomeUnknown() from None
    return credential
