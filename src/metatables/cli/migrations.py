from __future__ import annotations

import dataclasses
import json
import logging
import pathlib
import re
import sys
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from metatables.migrations import AlembicMetaTableMigration

import click
import typer

from metatables.client.endpoint import api_endpoint_scope


def _migration_function(name: str):
    from importlib import import_module

    return getattr(import_module("metatables.migrations"), name)


def _model(module: str, name: str):
    from importlib import import_module

    return getattr(import_module(f"metatables.models.{module}"), name)


def load_alembic_metatable_migration_provider(*args, **kwargs):
    return _migration_function("load_alembic_metatable_migration_provider")(*args, **kwargs)


def alembic_config_for_provider(*args, **kwargs):
    return _migration_function("alembic_config_for_provider")(*args, **kwargs)


def apply_mainsequence_migration_role(*args, **kwargs):
    return _migration_function("apply_mainsequence_migration_role")(*args, **kwargs)


def scaffold_migration_package(*args, **kwargs):
    return _migration_function("scaffold_migration_package")(*args, **kwargs)


def MetaTableMigrationConnectionRequest(*args, **kwargs):
    return _model("payloads", "MetaTableMigrationConnectionRequest")(*args, **kwargs)

migrations = typer.Typer(help="Alembic-owned MetaTable migration commands")
METATABLE_COLLECTION_ENDPOINT = "/meta-tables/"
TIME_INDEX_META_TABLE_COLLECTION_ENDPOINT = "/time-index-meta-tables/"
FINALIZE_MANAGED_ENDPOINT = "/meta-tables/finalize-managed/"
DEFAULT_SCAFFOLD_CODE_REPOSITORY_ROOT = pathlib.Path(".")
DEFAULT_SCAFFOLD_SOURCE_ROOT = pathlib.Path("src")

_migration_connections: ContextVar[ExitStack | None] = ContextVar("migration_connections", default=None)


def _close_migration_connections(function):
    @wraps(function)
    def run(*args, **kwargs):
        with api_endpoint_scope(), ExitStack() as connections:
            token = _migration_connections.set(connections)
            try:
                return function(*args, **kwargs)
            finally:
                _migration_connections.reset(token)
    return run


def _track_migration_connection(connection):
    stack = _migration_connections.get()
    if stack is not None and getattr(connection, "runtime_lease_uid", None):
        stack.callback(connection.close)


class _AlembicOutput:
    def __init__(self) -> None:
        self._chunks: list[str] = []

    def write(self, data: str) -> int:
        text = str(data)
        self._chunks.append(text)
        sys.stderr.write(text)
        sys.stderr.flush()
        return len(text)

    def flush(self) -> None:
        sys.stderr.flush()

    @property
    def has_visible_output(self) -> bool:
        return any(chunk.strip() for chunk in self._chunks)


class _AlembicLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:
            self.handleError(record)
            return
        print(message, file=sys.stderr, flush=True)


@contextmanager
def _forward_alembic_logging():
    logger_names = {"alembic"}
    logger_names.update(
        name
        for name in logging.Logger.manager.loggerDict
        if name == "alembic" or name.startswith("alembic.")
    )
    loggers = [logging.getLogger(name) for name in logger_names]
    previous_state = [(logger, logger.level, logger.propagate) for logger in loggers]
    handler = _AlembicLogHandler()
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter("[alembic] %(levelname)s %(name)s: %(message)s"))
    root_logger = logging.getLogger("alembic")
    root_logger.addHandler(handler)
    for logger in loggers:
        logger.setLevel(logging.DEBUG)
        logger.propagate = True
    root_logger.propagate = False
    try:
        yield
    finally:
        root_logger.removeHandler(handler)
        for logger, level, propagate in previous_state:
            logger.setLevel(level)
            logger.propagate = propagate


def _emit_status(message: str) -> None:
    print(f"[metatables migrations] {message}", file=sys.stderr, flush=True)


def _emit_progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _load_migration(provider: str | None) -> AlembicMetaTableMigration:
    provider_label = provider or "<default>"
    _emit_status(f"Loading migration provider {provider_label}...")
    try:
        migration = load_alembic_metatable_migration_provider(provider)
    except Exception as exc:
        raise typer.BadParameter(str(exc), param_hint="--provider") from exc
    _emit_status(
        "Loaded migration provider "
        f"package={migration.package} migration_namespace={migration.migration_namespace}"
    )
    return migration


def _load_alembic_command(command_name: str) -> Any:
    _emit_status(f"Importing Alembic command module for {command_name}...")
    try:
        from alembic import command
    except ImportError as exc:
        raise typer.BadParameter("Alembic is required for migration commands.") from exc
    _emit_status(f"Imported Alembic command module for {command_name}.")
    return command


def _coerce_alembic_version_path(version_path: str) -> str:
    try:
        from alembic import util
    except ImportError as exc:
        raise typer.BadParameter("Alembic is required for migration commands.") from exc
    return str(util.coerce_resource_to_filename(version_path))


def _emit_alembic_script_context(
    config: Any,
    *,
    target_revision: str | None = None,
) -> None:
    script_location = config.get_main_option("script_location")
    version_locations = config.get_main_option("version_locations")
    version_table = config.get_main_option("version_table")
    version_table_schema = config.get_main_option("version_table_schema")
    version_table_label = (
        f"{version_table_schema}.{version_table}"
        if version_table_schema not in (None, "")
        else version_table
    )
    version_locations_label = (
        version_locations.replace("\n", ", ") if version_locations else "<default>"
    )
    _emit_status(
        "Alembic script context "
        f"script_location={script_location} "
        f"version_locations={version_locations_label} "
        f"version_table={version_table_label}"
    )
    try:
        from alembic.script import ScriptDirectory
    except ImportError:
        _emit_status("Alembic ScriptDirectory is unavailable.")
        return

    try:
        script = ScriptDirectory.from_config(config)
    except Exception as exc:
        _emit_status(f"Alembic script directory could not be resolved: {exc}")
        return

    _emit_status(
        "Alembic script directory resolved "
        f"path={getattr(script, 'dir', None)} versions={getattr(script, 'versions', None)}"
    )
    try:
        heads = [str(head) for head in script.get_heads()]
    except Exception as exc:
        _emit_status(f"Alembic heads could not be resolved: {exc}")
        heads = []
    else:
        _emit_status(f"Alembic heads={','.join(heads) if heads else '<none>'}")

    if target_revision in (None, "", "base"):
        return
    if target_revision in ("head", "heads"):
        for head in heads:
            _emit_revision_path(script, head)
        return
    _emit_revision_path(script, target_revision)


def _emit_revision_path(script: Any, revision: str) -> None:
    try:
        resolved = script.get_revision(revision)
    except Exception as exc:
        _emit_status(f"Alembic revision {revision} could not be resolved: {exc}")
        return
    if resolved is None:
        _emit_status(f"Alembic revision {revision} was not found.")
        return
    _emit_status(
        "Alembic revision resolved "
        f"revision={resolved.revision} path={getattr(resolved, 'path', None)} "
        f"down_revision={resolved.down_revision}"
    )


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return value


def _emit(payload: Any, *, json_output: bool = False) -> None:
    if json_output or _json_output_enabled():
        typer.echo(json.dumps(_jsonable(payload), indent=2, ensure_ascii=False))
        return
    if isinstance(payload, str):
        typer.echo(payload)
        return
    for key, value in _jsonable(payload).items():
        typer.echo(f"{key}: {value}")


def _json_output_enabled() -> bool:
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return False
    root = ctx.find_root()
    obj = getattr(root, "obj", None) or {}
    return bool(obj.get("json_output"))


def _item_value(item: Any, key: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(key)
    return getattr(item, key, None)


def _contract_physical_table_name(item: Any) -> Any:
    contract = _item_value(item, "table_contract")
    if contract is None:
        return None
    physical = (
        contract.get("physical")
        if isinstance(contract, Mapping)
        else getattr(contract, "physical", None)
    )
    if physical is None:
        return None
    if isinstance(physical, Mapping):
        return physical.get("table_name")
    return getattr(physical, "table_name", None)


def _contract_physical_schema(item: Any) -> Any:
    physical_schema = _item_value(item, "physical_schema")
    if physical_schema not in (None, ""):
        return physical_schema
    contract = _item_value(item, "table_contract")
    if contract is None:
        return None
    physical = (
        contract.get("physical")
        if isinstance(contract, Mapping)
        else getattr(contract, "physical", None)
    )
    if physical is None:
        return None
    if isinstance(physical, Mapping):
        return (
            physical.get("schema")
            or physical.get("schema_")
            or physical.get("table_schema")
            or physical.get("schema_name")
        )
    return (
        getattr(physical, "schema", None)
        or getattr(physical, "schema_", None)
        or getattr(physical, "table_schema", None)
        or getattr(physical, "schema_name", None)
    )


def _meta_table_uid(item: Any) -> str | None:
    if item is None:
        return None
    if isinstance(item, Mapping):
        uid = item.get("meta_table_uid") or item.get("uid")
    else:
        uid = getattr(item, "meta_table_uid", None) or getattr(item, "uid", None)
    if uid in (None, ""):
        return None
    return str(uid)


def _metatable_message(
    *,
    endpoint: str,
    action: str,
    model: type[Any],
    item: Any,
) -> str:
    model_name = getattr(model, "__name__", repr(model))
    identifier = (
        _item_value(item, "identifier")
        or getattr(model, "__metatable_identifier__", None)
        or model_name
    )
    uid = _item_value(item, "meta_table_uid") or _item_value(item, "uid")
    physical_schema = _contract_physical_schema(item)
    physical_table_name = _item_value(item, "physical_table_name") or _contract_physical_table_name(
        item
    )
    provisioning_status = _item_value(item, "provisioning_status")
    created = _item_value(item, "created")
    matched_by = _item_value(item, "matched_by")
    finalized = _item_value(item, "finalized")
    physical_table_exists = _item_value(item, "physical_table_exists")
    error = _item_value(item, "error")

    parts = [
        f"POST {endpoint}",
        f"{action} MetaTable identifier={identifier}",
    ]
    if model_name != identifier:
        parts.append(f"model={model_name}")
    if uid not in (None, ""):
        parts.append(f"uid={uid}")
    if physical_schema not in (None, ""):
        parts.append(f"physical_schema={physical_schema}")
    if physical_table_name not in (None, ""):
        parts.append(f"physical_table={physical_table_name}")
    if provisioning_status not in (None, ""):
        parts.append(f"provisioning_status={provisioning_status}")
    if created is not None:
        parts.append(f"created={created}")
    if matched_by not in (None, ""):
        parts.append(f"matched_by={matched_by}")
    if finalized is not None:
        parts.append(f"finalized={finalized}")
    if physical_table_exists is not None:
        parts.append(f"physical_table_exists={physical_table_exists}")
    if error not in (None, "", {}):
        parts.append(f"error={json.dumps(error, sort_keys=True, default=str)}")
    return " ".join(parts)


def _collection_create_endpoint_for_items(items: Sequence[Any]) -> str:
    if items and all(_item_value(item, "time_index_name") not in (None, "") for item in items):
        return TIME_INDEX_META_TABLE_COLLECTION_ENDPOINT
    return METATABLE_COLLECTION_ENDPOINT


def _collection_create_endpoint_for_item(item: Any) -> str:
    if isinstance(item, _model("time_index", "TimeIndexMetaTable")):
        return TIME_INDEX_META_TABLE_COLLECTION_ENDPOINT
    if _item_value(item, "time_index_name") not in (None, ""):
        return TIME_INDEX_META_TABLE_COLLECTION_ENDPOINT
    return METATABLE_COLLECTION_ENDPOINT


def _emit_metatable_reservation_request(
    models: Sequence[type[Any]],
    tables: Sequence[Any],
) -> None:
    endpoint = _collection_create_endpoint_for_items(tables)
    table_names = []
    for model, table in zip(models, tables, strict=True):
        table_names.append(
            str(
                _item_value(table, "physical_table_name")
                or _item_value(table, "identifier")
                or getattr(model, "__metatable_identifier__", None)
                or getattr(model, "__name__", repr(model))
            )
        )
    _emit_status(
        f"Sending POST {endpoint} collection-create request for {len(tables)} "
        f"MetaTables table_names={','.join(table_names)}"
    )


def _emit_metatable_reservation(model: type[Any], item: Any) -> None:
    action = "active" if _item_value(item, "provisioning_status") == "active" else "reserved"
    _emit_progress(
        _metatable_message(
            endpoint=_collection_create_endpoint_for_item(item),
            action=action,
            model=model,
            item=item,
        ),
    )


def _finalization_item_failed(item: Any) -> bool:
    return (
        _item_value(item, "provisioning_status") != "active"
        or _item_value(item, "physical_table_exists") is False
        or _item_value(item, "error") not in (None, "", {})
    )


def _emit_metatable_finalization(model: type[Any], item: Any) -> None:
    finalized = _item_value(item, "finalized")
    if _finalization_item_failed(item):
        action = "finalize-failed"
    elif finalized is False:
        action = "active"
    else:
        action = "finalized"
    _emit_progress(
        _metatable_message(
            endpoint=FINALIZE_MANAGED_ENDPOINT,
            action=action,
            model=model,
            item=item,
        ),
    )


def _prepare_alembic_config(
    migration: AlembicMetaTableMigration,
    *,
    timeout: float | None,
    ttl_seconds: int,
    alembic_output: _AlembicOutput,
    prepare_provider_metatables: bool = True,
) -> tuple[Any, Any]:
    from metatables.migrations.runner import prepared_migration

    stack = _migration_connections.get()
    if stack is None:
        raise RuntimeError("Migration preparation requires connection cleanup scope.")
    return stack.enter_context(prepared_migration(
        migration, timeout=timeout, ttl_seconds=ttl_seconds, stdout=alembic_output,
        reserve_tables=prepare_provider_metatables,
    ))


def _build_revision_alembic_config(
    migration: AlembicMetaTableMigration,
    *,
    sqlalchemy_url: str | None,
    requires_database: bool,
    timeout: float | None,
    ttl_seconds: int,
    alembic_output: _AlembicOutput,
) -> Any:
    if requires_database and not sqlalchemy_url:
        prepared, config = _prepare_alembic_config(
            migration, timeout=timeout, ttl_seconds=ttl_seconds, alembic_output=alembic_output,
            prepare_provider_metatables=False)
        _assert_autogenerate_baseline_visible(migration, prepared, config, timeout=timeout)
        # Only now, so that a refused baseline reserves no table (MetaTables #127).
        migration.prepare_for_alembic(timeout=timeout)
        return config
    return alembic_config_for_provider(
        migration, sqlalchemy_url=sqlalchemy_url or "postgresql://",
        stdout=alembic_output, output_buffer=alembic_output,
    )


def _active_table_refs(prepared: Any, *, timeout: float | None) -> list[tuple[str, str]]:
    uids = prepared.meta_table_uids
    if not uids:
        return []
    refs: list[tuple[str, str]] = []
    for item in _model("meta_table", "MetaTable").filter_by_body(
        uid__in=uids, provisioning_status="active", limit=len(uids), timeout=timeout
    ):
        table_name = _item_value(item, "physical_table_name") or _contract_physical_table_name(item)
        if table_name in (None, ""):
            continue
        refs.append((str(_contract_physical_schema(item) or "public"), str(table_name)))
    return list(dict.fromkeys(refs))


def _assert_autogenerate_baseline_visible(
    migration: AlembicMetaTableMigration, prepared: Any, config: Any, *, timeout: float | None
) -> None:
    """Judge the baseline by what is applied: the version table and the active tables."""
    from alembic.script import ScriptDirectory

    with _forward_alembic_logging():
        script = ScriptDirectory.from_config(config)
        script_heads = script.get_heads()
    if not script_heads:
        _emit_status("No existing Alembic heads; allowing initial autogenerate baseline.")
        return

    active = _active_table_refs(prepared, timeout=timeout)

    from sqlalchemy import inspect

    from metatables.migrations.connection import migration_engine
    from metatables.migrations.runner import _heads

    visible, missing = [], []
    with migration_engine(config) as engine, engine.connect() as connection:
        applied = _heads(connection, migration, config)
        inspector = inspect(connection)
        for schema, table_name in active:
            if schema == "public":
                schema = None if connection.dialect.name in {"sqlite", "mysql"} else config.attributes.get("metatables_default_schema") or schema
            (visible if inspector.has_table(table_name, schema=schema) else missing).append((schema, table_name))

    # The condition Alembic autogenerates on, checked before anything is reserved.
    if set(script.get_revisions(applied)) != set(script.get_revisions("heads")):
        reason = (
            f"its version table {migration.version_table} is at {','.join(applied) or '<none>'}, "
            f"not at {','.join(script_heads)}"
        )
    elif missing and not visible:
        sample = ",".join(_format_table_ref(ref) for ref in missing[:5])
        reason = f"the migration connection sees none of its active tables ({sample})"
    else:
        _emit_status(
            "Alembic autogenerate baseline is visible "
            f"existing_tables={len(visible)} missing_tables={len(missing)}."
        )
        if missing:
            sample = ",".join(_format_table_ref(ref) for ref in missing[:5])
            _emit_status(
                "Some active provider tables were not visible during preflight; "
                f"Alembic treats them as new where models still declare them. sample={sample}"
            )
        return

    raise RuntimeError(
        f"Refusing to autogenerate for provider {migration.migration_provider_key}: {reason}. "
        "A schema diff needs the applied baseline. Apply the existing revisions with "
        "`metatables migrations upgrade ... head`, or fix the migration connection/table "
        "visibility before running revision again."
    )


def _format_table_ref(ref: tuple[str | None, str]) -> str:
    schema, table_name = ref
    return f"{schema}.{table_name}" if schema not in (None, "") else table_name


def _next_sequential_revision_id(
    migration: AlembicMetaTableMigration,
    *,
    alembic_output: _AlembicOutput,
) -> str:
    _emit_status("Importing Alembic ScriptDirectory for revision id scan...")
    try:
        from alembic.script import ScriptDirectory
    except ImportError as exc:
        raise RuntimeError("Alembic is required for revision generation.") from exc
    _emit_status("Imported Alembic ScriptDirectory.")

    _emit_status("Scanning Alembic revision directory for next sequential id...")
    with _forward_alembic_logging():
        script = ScriptDirectory.from_config(
            alembic_config_for_provider(
                migration,
                sqlalchemy_url="postgresql://",
                stdout=alembic_output,
                output_buffer=alembic_output,
            )
        )
        heads = list(script.get_heads())
    if len(heads) > 1:
        raise typer.BadParameter(
            "Sequential revision IDs require a single Alembic head. Pass --rev-id "
            "explicitly for branched histories.",
            param_hint="--rev-id",
        )
    if heads and not re.fullmatch(r"\d{4,}", str(heads[0])):
        raise typer.BadParameter(
            "Sequential revision IDs require the current Alembic head to be numeric. "
            "Pass --rev-id explicitly for non-numeric histories.",
            param_hint="--rev-id",
        )

    numeric_revisions: list[int] = []
    with _forward_alembic_logging():
        for revision in script.walk_revisions():
            revision_id = str(revision.revision)
            if re.fullmatch(r"\d{4,}", revision_id):
                numeric_revisions.append(int(revision_id))
    next_revision_id = f"{max(numeric_revisions, default=0) + 1:04d}"
    _emit_status(f"Next Alembic revision id is {next_revision_id}.")
    return next_revision_id


@migrations.command("scaffold")
def scaffold(
    package: str = typer.Option(
        ...,
        "--package",
        help="CodeRepository package or migration provider package name, for example msm.",
    ),
    namespace: str = typer.Option(
        ...,
        "--namespace",
        help=(
            "Name of this provider: its migration namespace, its revisions folder under "
            "versions/, and the catalog namespace of its Alembic version table. Tables "
            "declare their own namespaces on the models; a further namespace needs no new "
            "provider, folder or revision."
        ),
    ),
    metadata: str = typer.Option(
        ...,
        "--metadata",
        help="Target SQLAlchemy metadata reference in module:object form.",
    ),
    module: str = typer.Option(
        "migrations",
        "--module",
        help="Python module to create, for example migrations or msm.migrations.",
    ),
    code_repository_root: pathlib.Path = typer.Option(  # noqa: B008
        DEFAULT_SCAFFOLD_CODE_REPOSITORY_ROOT,
        "--code-repository-root",
        help="CodeRepository checkout root where the source tree lives.",
    ),
    source_root: pathlib.Path = typer.Option(  # noqa: B008
        DEFAULT_SCAFFOLD_SOURCE_ROOT,
        "--source-root",
        help="Source root under the CodeRepository checkout root.",
    ),
    base: str | None = typer.Option(
        None,
        "--base",
        help="Optional CodeRepository declarative base reference in module:object form.",
    ),
    models: str | None = typer.Option(
        None,
        "--models",
        help="Optional model registry function reference in module:object form.",
    ),
    alembic_version_name: str = typer.Option(
        "CodeRepositoryAlembicVersion",
        "--alembic-version-name",
        help="Generated Alembic version MetaTable class name.",
    ),
    alembic_version_identifier: str | None = typer.Option(
        None,
        "--alembic-version-identifier",
        help="Generated Alembic version MetaTable identifier.",
    ),
    alembic_version_schema: str | None = typer.Option(
        "public",
        "--alembic-version-schema",
        help="Physical schema for the Alembic version table. Pass an empty string for no schema.",
    ),
    alembic_version_table_name: str = typer.Option(
        "alembic_version",
        "--alembic-version-table-name",
        help="Physical Alembic version table name.",
    ),
    branch_access: list[str] | None = typer.Option(
        None,
        "--branch-access",
        help=(
            "Role of every workload deployed from this repository's branch on a namespace, "
            "as NAMESPACE=ROLE; repeat for each namespace (ADR 0029). Never owner. Written "
            "into the provider as branch_access."
        ),
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite changed scaffold files.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Create a MetaTables migration package skeleton."""
    from metatables.migrations.branch_access import parse_branch_access_options

    normalized_schema = alembic_version_schema
    if normalized_schema == "":
        normalized_schema = None
    try:
        declared_branch_access = parse_branch_access_options(branch_access)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--branch-access") from exc
    try:
        result = scaffold_migration_package(
            code_repository_root=code_repository_root,
            module=module,
            package=package,
            namespace=namespace,
            metadata_ref=metadata,
            base_ref=base,
            model_registry_ref=models,
            alembic_version_name=alembic_version_name,
            alembic_version_identifier=alembic_version_identifier,
            alembic_version_schema=normalized_schema,
            alembic_version_table_name=alembic_version_table_name,
            source_root=source_root,
            force=force,
            branch_access=declared_branch_access,
        )
    except (FileExistsError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    for file in result.files:
        _emit_status(f"Scaffold {file.action} {file.path}")
    _emit(
        {
            "root": str(result.root),
            "files": [{"path": str(file.path), "action": file.action} for file in result.files],
        },
        json_output=json_output,
    )


@migrations.command("current")
@_close_migration_connections
def current(
    provider: str | None = typer.Option(
        None,
        "--provider",
        help="Migration provider reference, for example msm.migrations:migration.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
    timeout: float | None = typer.Option(None, "--timeout"),
    ttl_seconds: int = typer.Option(900, "--ttl-seconds", min=60, max=3600),
) -> None:
    """Show the application's current Alembic revisions on the selected database."""
    from metatables.migrations.runner import run_migration
    run_migration(provider, operation="current", timeout=timeout, ttl_seconds=ttl_seconds,
                  stdout=_AlembicOutput(), verbose=verbose)


@migrations.command("revision")
@_close_migration_connections
def revision(
    message: str | None = typer.Option(
        None,
        "--message",
        "-m",
        help="Alembic revision message. Defaults to 'migration'.",
    ),
    autogenerate: bool = typer.Option(
        True,
        "--autogenerate/--no-autogenerate",
        help="Compare provider metadata against the selected database with Alembic autogenerate.",
    ),
    provider: str | None = typer.Option(
        None,
        "--provider",
        help="Migration provider reference, for example msm.migrations:migration.",
    ),
    rev_id: str | None = typer.Option(None, "--rev-id", help="Explicit Alembic revision id."),
    head: str = typer.Option("head", "--head", help="Alembic head to base the revision on."),
    timeout: float | None = typer.Option(
        None,
        "--timeout",
        help="Request timeout for the revision migration connection when --sqlalchemy-url is omitted.",
    ),
    ttl_seconds: int = typer.Option(
        900,
        "--ttl-seconds",
        min=60,
        max=3600,
        help="Compatibility value; database login expiry is managed by the environment.",
    ),
    sqlalchemy_url: str | None = typer.Option(
        None,
        "--sqlalchemy-url",
        help="Optional authoring database URL; defaults to the selected environment connection.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Create a normal Alembic revision for the selected provider."""

    command = _load_alembic_command("revision")
    migration = _load_migration(provider)
    if autogenerate:
        # Before anything is reserved in the catalog or connected to.
        try:
            migration.require_autogenerate_target()
        except RuntimeError as exc:
            _emit_status(str(exc))
            raise typer.Exit(1) from exc
    resolved_message = (message or "").strip() or "migration"
    alembic_output = _AlembicOutput()
    resolved_rev_id = rev_id or _next_sequential_revision_id(
        migration,
        alembic_output=alembic_output,
    )
    config = _build_revision_alembic_config(
        migration,
        sqlalchemy_url=sqlalchemy_url,
        requires_database=autogenerate,
        timeout=timeout,
        ttl_seconds=ttl_seconds,
        alembic_output=alembic_output,
    )
    _emit_alembic_script_context(config, target_revision=head)
    _emit_status(f"Starting Alembic revision now rev_id={resolved_rev_id}...")
    revision_kwargs = {
        "message": resolved_message,
        "autogenerate": autogenerate,
        "rev_id": resolved_rev_id,
        "head": head,
    }
    version_path = migration.resolved_version_path()
    if version_path is not None:
        revision_kwargs["version_path"] = _coerce_alembic_version_path(version_path)
    from metatables.migrations.runner import execution_lock
    with execution_lock, _forward_alembic_logging():
        script = command.revision(config, **revision_kwargs)
    _emit_status("Alembic revision finished.")
    _emit(
        {
            "revision": getattr(script, "revision", None),
            "path": getattr(script, "path", None),
            "package": migration.package,
            "migration_namespace": migration.migration_namespace,
        },
        json_output=json_output,
    )


@migrations.command("upgrade")
def upgrade(
    target_revision: str = typer.Argument("head", help="Target Alembic revision."),
    provider: str | None = typer.Option(None, "--provider", help="Application provider, e.g. ledger.migrations:migration."),
    timeout: float = typer.Option(300, "--timeout", min=1),
    ttl_seconds: int = typer.Option(900, "--ttl-seconds", min=60, max=3600),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Run the application's Alembic upgrade and finalize its catalog tables."""
    _execute_migration("upgrade", provider, target_revision, timeout, ttl_seconds, json_output)


@migrations.command("downgrade")
def downgrade(
    target_revision: str = typer.Argument(..., help="Target Alembic downgrade revision."),
    provider: str | None = typer.Option(None, "--provider", help="Application provider, e.g. ledger.migrations:migration."),
    timeout: float = typer.Option(300, "--timeout", min=1),
    ttl_seconds: int = typer.Option(900, "--ttl-seconds", min=60, max=3600),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Run the application's Alembic downgrade and reconcile its catalog tables."""
    _execute_migration("downgrade", provider, target_revision, timeout, ttl_seconds, json_output)


def _execute_migration(operation, provider, revision, timeout, ttl_seconds, json_output):
    from metatables.migrations.runner import run_migration
    with _forward_alembic_logging():
        result = run_migration(provider, operation=operation, revision=revision, timeout=timeout,
                               ttl_seconds=ttl_seconds, stdout=_AlembicOutput())
    _emit(result, json_output=json_output)
