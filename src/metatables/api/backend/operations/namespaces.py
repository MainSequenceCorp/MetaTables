"""A table's namespace: who may put a table in it, and the schema behind it (ADR 0042)."""

from __future__ import annotations

import logging

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from metatables.api.backend.backends.registry import engine_descriptor
from metatables.api.backend.contracts.table_contracts import IDENTIFIER_RE
from metatables.api.backend.domain.catalog_rules import (
    CatalogAccessError,
    CatalogInvariantError,
    namespace_name,
)
from metatables.api.backend.domain.permission_rules import (
    TrustedActorFacts,
    allowing,
    editor_grantee,
    is_workload,
    own_branch,
)
from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository, owning_branch
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import MetaTable, Namespace, NamespaceGrant
from metatables.contracts.namespaces import (
    NAMESPACE_MAX_LENGTH,
    SQLITE_SEPARATOR,
    is_default_schema,
    sqlite_table_name,
)

logger = logging.getLogger(__name__)


def managed_relation(catalog, source: RuntimeDataSource, *, namespace: str | None,
                     schema: str | None, table: str) -> tuple[str, str]:
    """The schema and name a managed table is stored under.

    The namespace decides the schema, so a request may leave the schema out but not name
    another one. On SQLite the same request stores ``ledger.account`` as ``ledger__account``;
    that stored name is accepted there too, because it is what the catalog returns.
    """
    default = catalog.registration_schema(source, None)
    in_default = is_default_schema(schema) or schema == default
    if namespace is None:
        if not in_default:
            raise CatalogInvariantError(
                f"A managed table is in schema {schema!r} only through namespace {schema!r}. "
                "Set the table's namespace.")
        stored = table
    elif schema in (None, "", namespace):
        stored = table if catalog.namespaces_are_schemas else sqlite_table_name(namespace, table)
    elif (in_default and not catalog.namespaces_are_schemas
          and table.startswith(namespace + SQLITE_SEPARATOR)):
        stored, table = table, table[len(namespace + SQLITE_SEPARATOR):]
    else:
        raise CatalogInvariantError(
            f"The table's namespace is {namespace!r}, so its schema is {namespace!r}, not {schema!r}.")
    if len(table) > NAMESPACE_MAX_LENGTH or not IDENTIFIER_RE.fullmatch(table):
        raise CatalogInvariantError(
            "physical_table_name must be an unqualified SQL identifier of 1–63 characters")
    return (namespace if namespace is not None and catalog.namespaces_are_schemas else default), stored


def external_namespace(catalog, source: RuntimeDataSource, *, declared: str | None,
                       schema: str | None, table: str) -> str | None:
    """The namespace of a table MetaTables did not create: the schema it is in.

    SQLite has no schemas, so there it is the one its declared namespace's name gives, if any.
    """
    declared = (declared or "").strip() or None
    if catalog.namespaces_are_schemas:
        if declared is not None and declared != schema:
            raise CatalogInvariantError(
                f"An external table's namespace is the schema it is in, {schema!r}, not {declared!r}.")
        return schema or None
    if declared is None:
        return None
    name = namespace_name(declared)
    if not table.startswith(name + SQLITE_SEPARATOR):
        raise CatalogInvariantError(
            f"On SQLite a table of namespace {name!r} is named {name + SQLITE_SEPARATOR}…, not {table!r}. "
            "Register it without a namespace.")
    return name


def namespace_owners(session: Session, namespace: Namespace, actor: TrustedActorFacts) -> list[dict]:
    """The namespace's owners, when the caller can see the namespace."""
    if session.scalar(select(Namespace.uid).where(
            Namespace.uid == namespace.uid, GrantRepository.namespace_view_predicate(actor))) is None:
        return []
    return [{"principal_kind": grant.principal_kind, "principal_uid": str(grant.principal_uid)}
            for grant in session.scalars(select(NamespaceGrant).where(
                NamespaceGrant.namespace_uid == namespace.uid, NamespaceGrant.access_level == "owner"))]


def admit_namespace(session: Session, actor: TrustedActorFacts, *, source_uid, name: str,
                    external: bool = False) -> tuple[TrustedActorFacts, Namespace]:
    """The namespace ``name``, once the caller holds ``tables.create`` on it.

    A missing namespace is created by whoever puts a table into it (ADR 0024): a person owns
    it; a workload gets editor, and the people who manage that workload manage the
    namespace's access. A managed namespace also gets its schema here.
    """
    lock_catalog(session)
    repository = CatalogRepository(session)
    namespace = repository.namespace_named(data_source_uid=source_uid, name=name)
    if namespace is not None:
        actor = _require_create(session, actor, namespace)
    else:
        if external:
            _refuse_other_spelling(session, source_uid, name)
        workload = is_workload(actor)
        # A workload's branch owns what it creates (#182); a workload with none, such as an
        # external workload, gets editor itself.
        branch = own_branch(actor) if workload else None
        namespace = create_namespace(session, source_uid=source_uid, name=name, external=external,
                                     created_by_workload_uid=actor.user_uid if workload else None)
        grants = GrantRepository(session)
        if branch is not None:
            grants.set_owning_branch(namespace_uid=namespace.uid, branch_uid=branch,
                                     granted_by_user_uid=actor.user_uid)
        else:
            grants.set_namespace_grant(
                namespace_uid=namespace.uid, principal_kind="user", principal_uid=actor.user_uid,
                role="editor" if workload else "owner", granted_by_user_uid=actor.user_uid, source="creator")
    ensure_container(session, namespace, external=external)
    return actor, namespace


def prepare_namespace(session: Session, actor: TrustedActorFacts, *, source_uid, name: str) -> None:
    """Where creating a namespace commits, do it before the request has anything to commit.

    Only for the runtime DataSource: managed tables are in no other, and registration refuses them.
    """
    if (not _catalog(session).transactional_ddl
            and source_uid == CatalogRepository(session).runtime_source_uid()):
        admit_namespace(session, actor, source_uid=source_uid, name=name)


def _require_create(session: Session, actor: TrustedActorFacts, namespace: Namespace) -> TrustedActorFacts:
    grants = GrantRepository(session)
    current = allowing(actor, lambda candidate: grants.may_access_namespace(
        namespace_uid=namespace.uid, actor=candidate, action="tables.create"))
    if current is not None:
        return current
    caller, name = str(actor.user_uid), namespace.name
    grantee, how, branch = editor_grantee(actor)
    owner = owning_branch(session, namespace.uid)
    if owner is not None:
        # Another application's namespace: its tables are that branch's (#182).
        recovery = (f"Namespace {name!r} is owned by branch {owner}, another application's. "
                    f"Put the table in a namespace of your own, or ask an owner of {name!r} to "
                    f"share it with {grantee}{how}.")
        if branch is not None:
            recovery += (f" If this application moved here from that branch, ask them to move the namespace's "
                         f"ownership to branch {branch} (Namespace.set_owning_branch).")
    else:
        recovery = (f"Ask an owner of the namespace, or a manager of the workload that created it, "
                    f"to grant {grantee} editor on it{how}.")
    raise CatalogAccessError(
        "namespace_access_required",
        f"Caller {caller} lacks tables.create on namespace {name!r}. {recovery}",
        caller_user_uid=caller, namespace=name, action="tables.create",
        owners=namespace_owners(session, namespace, actor),
        **({"caller_branch_uid": str(branch)} if branch is not None else {}),
        **({"owning_branch_uid": str(owner)} if owner is not None else {}),
    )


def create_namespace(session: Session, *, source_uid, name: str, external: bool = False,
                     description: str | None = None, created_by_workload_uid=None) -> Namespace:
    """A new namespace's row. ``ensure_container`` then gives a managed one its schema."""
    catalog = _catalog(session)
    if not external and catalog.namespaces_are_schemas:
        _refuse_existing_container(session, catalog, name)
    namespace, _ = CatalogRepository(session).get_or_create_namespace(
        data_source_uid=source_uid, name=name, description=description,
        container="external" if external and catalog.namespaces_are_schemas else "none",
        created_by_workload_uid=created_by_workload_uid)
    return namespace


def ensure_container(session: Session, namespace: Namespace, *, external: bool = False) -> None:
    """Give the namespace its schema, in the transaction that records it.

    MySQL commits when it creates a database. There the namespace is first recorded as
    ``creating``, which ends the caller's transaction, and a retry completes it.
    """
    catalog = _catalog(session)
    if namespace.container == "managed":
        return
    if not catalog.namespaces_are_schemas:
        if not external:
            _refuse_tables_elsewhere(session, catalog, namespace)
        return
    if external or namespace.container == "external":
        if not external:
            raise CatalogInvariantError(
                f"Namespace {namespace.name!r} is a schema that MetaTables did not create, so it cannot "
                "create tables in it. Use another namespace.")
        if namespace.container == "none":
            _refuse_tables_elsewhere(session, catalog, namespace)
            namespace.container = "external"
            session.flush()
        return
    if namespace.container == "none":
        _refuse_tables_elsewhere(session, catalog, namespace)
        _refuse_existing_container(session, catalog, namespace.name)
    elif not catalog.container_is_empty(session.connection(), namespace.name):
        # ``creating``, yet with tables: someone else made it after our attempt failed.
        _refuse_existing_container(session, catalog, namespace.name)
    if catalog.transactional_ddl:
        _create_container(session, catalog, namespace.name)
        namespace.container = "managed"
        session.flush()
        return
    namespace.container = "creating"
    uid, name = namespace.uid, namespace.name
    session.commit()
    _create_container(session, catalog, name)
    lock_catalog(session)
    session.get(Namespace, uid, populate_existing=True).container = "managed"
    session.commit()
    lock_catalog(session)


def _catalog(session: Session):
    """Managed tables are in the catalog's own database, so its engine is theirs."""
    return engine_descriptor(session.get_bind().dialect.name).catalog


def _create_container(session: Session, catalog, name: str) -> None:
    try:
        catalog.create_container(session.connection(), name)
    except DBAPIError as exc:
        if exc.connection_invalidated:
            raise
        logger.warning("The database did not create schema %s", name, exc_info=True)
        raise CatalogInvariantError(
            f"The database did not create schema {name!r}. The DataSource login must be allowed to create "
            "schemas; on MySQL, to create databases and to grant access to them. The API's log has the "
            "database's error.") from exc


def _refuse_other_spelling(session: Session, source_uid, name: str) -> None:
    """Where ``LEDGER`` is schema ``ledger``, it is not a namespace of its own."""
    if _catalog(session).schema_case_sensitive:
        return
    known = session.scalar(select(Namespace.name).where(
        Namespace.data_source_uid == source_uid, func.lower(Namespace.name) == name.strip().lower()))
    if known is not None:
        raise CatalogInvariantError(f"Schema {name!r} is namespace {known!r}. Write its name that way.")


def _refuse_existing_container(session: Session, catalog, name: str) -> None:
    if catalog.container_exists(session.connection(), name):
        raise CatalogInvariantError(
            f"The database already has a schema named {name!r} that MetaTables did not create. "
            "Another application may own it. Use another namespace.")


def _refuse_tables_elsewhere(session: Session, catalog, namespace: Namespace) -> None:
    """A namespace from before it was a schema keeps its tables where they are.

    Its application would otherwise find none of them in the new schema and create them
    again, empty.
    """
    outside = or_(MetaTable.physical_schema.is_(None), MetaTable.physical_schema != namespace.name)
    if catalog.namespaces_are_schemas:
        where, recovery = f"outside schema {namespace.name!r}", "Move them into it first."
    else:
        prefix = namespace.name + SQLITE_SEPARATOR
        outside = and_(outside, ~MetaTable.physical_table_name.startswith(prefix, autoescape=True))
        where, recovery = f"whose names do not begin with {prefix!r}", "Rename them first."
    elsewhere = session.scalar(select(func.count()).select_from(MetaTable).where(
        MetaTable.namespace_uid == namespace.uid, outside))
    if elsewhere:
        raise CatalogInvariantError(
            f"Namespace {namespace.name!r} has {elsewhere} tables {where}, from "
            f"before a namespace was a schema (ADR 0042). {recovery}")
