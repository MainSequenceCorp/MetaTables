"""Explicit, mode-independent initialization of the selected runtime database."""
import json
import logging
import os
import traceback
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Lock
from time import perf_counter
from types import SimpleNamespace
from typing import Literal
from uuid import UUID, uuid4

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import inspect, select
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker

from metatables.api.app.auth.boundary import AdmittedCaller, require_admin
from metatables.api.backend.backends.contracts import CatalogConfigurationError
from metatables.api.backend.integrations.catalog_data_sources import (
    parse_configuration,
    resolve_source,
)
from metatables.api.backend.integrations.credential_store import (
    CredentialStoreError,
    SDKCredentialStore,
    UnavailableCredentialStore,
    bind_store,
)
from metatables.api.backend.integrations.local_workspace import _bind_file, _read_marker
from metatables.api.backend.integrations.runtime_binding import RuntimeStorageBinding
from metatables.api.backend.operations.bootstrap_timing import bootstrap_phase
from metatables.api.backend.persistence.database import (
    create_catalog_engine,
    migration_config,
    upgrade_catalog,
)
from metatables.api.backend.persistence.models import (
    Base,
    DataSource,
    MetaTable,
    PhysicalOperation,
)
from metatables.contracts.log import redact
from metatables.contracts.runtime import RuntimeBootstrapDescriptor

VERSION_TABLE = "metatables_catalog_version"
logger = logging.getLogger("metatables.bootstrap")
_scripts: dict[str, tuple[tuple, ScriptDirectory]] = {}


def catalog_scripts() -> ScriptDirectory:
    """The API's current migration files, loaded again only when they change.

    Alembic executes every revision module to answer even ``get_heads()``, which
    each runtime-context request used to pay for (MetaTables #106). Listing the
    files' names, sizes and times still shows a file added while the API runs. A
    failed load is not kept.
    """
    config = migration_config()
    location = config.get_main_option("script_location")
    try:
        files = tuple(sorted((entry.name, entry.stat().st_size, entry.stat().st_mtime_ns)
                             for entry in os.scandir(Path(location) / "versions") if entry.name.endswith(".py")))
    except OSError:
        files = None
    kept = _scripts.get(location)
    if files is not None and kept is not None and kept[0] == files:
        return kept[1]
    scripts = ScriptDirectory.from_config(config)
    scripts.get_heads()
    if files is not None:
        _scripts[location] = (files, scripts)
    return scripts


class RuntimeSourceInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    display_name: str = Field(min_length=1, max_length=255)
    class_type: str
    configuration: dict


class BootstrapError(RuntimeError):
    pass


def server_diagnostic(exc):
    """The database server's SQLSTATE and primary message, never SQL text, parameters or driver text."""
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    return code, getattr(getattr(orig, "diag", None), "message_primary", None)


def insufficient_privilege(exc):
    """The database's own message for a missing privilege, never SQL text or parameters."""
    code, message = server_diagnostic(exc)
    return message if code == "42501" and message else None


def failure_cause(exc):
    """The part of an unexpected failure that callers may see.

    Its type and, when the database server answered, the SQLSTATE and primary
    message. Driver text can carry hosts, connection strings or secrets, so it
    reaches only the redacted log written by `log_failure`.
    """
    code, message = server_diagnostic(exc)
    cause = type(exc).__name__ + (f" {code}" if code else "")
    return f"{cause}: {redact(' '.join(str(message).split()))}" if message else cause


def log_failure(event, exc):
    """Log an unexpected failure with its traceback, redacted like run log records.

    Returns the failure's caller-visible cause for the error message.
    """
    cause = failure_cause(exc)
    lines = "".join(traceback.format_exception(exc)).rstrip().splitlines()
    logger.error("%s (%s).\n%s", event, cause, "\n".join(redact(line) for line in lines))
    return cause


class DestroyLocalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    confirmation: Literal["DESTROY"]


class RuntimeBootstrap:
    def __init__(self, config, identity):
        self.config, self.identity = config, identity
        self.credential_store = UnavailableCredentialStore() if config.local_mode else SDKCredentialStore()
        self.candidate = None
        self.owner = None
        self.reader = None
        self.engine = None
        self.backend = None
        self.factory = None
        self.resources = ExitStack()
        self.lock = Lock()
        self.status = "unconfigured"
        self.error = None
        # The deployment's report of which branch owns each namespace (#182).
        self.namespace_owners = None
        self.current = []
        self.expected = list(catalog_scripts().get_heads())
        self.workspace = identity.workspace if identity else None
        self.active = False
        self.uid = None
        self.declaration = None
        # Local mode only: the developer's SQLite selection. Hosted reads its deployment.
        self.saved_path = (config.configuration_path or Path.cwd() / "configuration.yaml").resolve().parent / ".local/runtime-data-sources.json"
        self.save_local_selection = False

    def descriptor(self, user_uid, *, is_admin=False):
        return dict(status=self.status, error=self.error, candidate=self.candidate if is_admin else None,
                    managed_by="settings" if self.config.local_mode else "deployment",
                    declaration=self.declaration.model_dump(mode="json") if is_admin and self.declaration else None,
                    can_configure=is_admin and self.config.local_mode,
                    selected_source_uid=str(self.uid) if self.uid else None,
                    **self.migration_descriptor(),
                    active=self.active)

    def migration_descriptor(self):
        """Compare live Alembic heads with the files without applying migrations."""
        result = dict(current_revisions=[], required_revisions=[], pending_revisions=[],
                      migration_status="unavailable", migration_error=None)
        try:
            script = catalog_scripts()
            result["required_revisions"] = sorted(script.get_heads())
            if not result["required_revisions"]:
                raise ValueError("Migration files have no head revision")
        except Exception as exc:
            cause = log_failure("Cannot read the API's migration files", exc)
            result["migration_error"] = f"Cannot read the API's migration files ({cause}). Check the migration directory and refresh."
            return result
        if not self.candidate:
            result["migration_status"] = "unconfigured"
            return result
        if self.status == "migrating":
            result.update(current_revisions=self.current, migration_status="migrating")
            return result
        try:
            engine = self.reader if self.reader is not None else self.open_engine()
            if engine is not None:
                with engine.connect() as connection:
                    result["current_revisions"] = sorted(MigrationContext.configure(
                        connection, opts={"version_table": VERSION_TABLE}).get_current_heads())
        except Exception as exc:
            cause = log_failure("Cannot read the database's applied migrations", exc)
            result["migration_error"] = f"Cannot read the database's applied migrations ({cause}). Check its connection and refresh."
            return result
        try:
            current = result["current_revisions"]
            known = {revision.revision for revision in script.walk_revisions()}
            if not set(current).issubset(known):
                raise ValueError("Unknown database revision")
            pending = list(script.iterate_revisions("heads", tuple(current)))
            result["pending_revisions"] = [revision.revision for revision in reversed(pending)]
            if not pending and set(current) != set(result["required_revisions"]):
                raise ValueError("Database heads do not match the migration files")
            result["migration_status"] = "pending" if pending else "up_to_date"
        except Exception:
            logger.warning("Database revision is not compatible with the migration files", exc_info=True)
            result.update(migration_status="incompatible",
                          migration_error="The database revision is not compatible with these migration files. Review the migration history before applying changes.")
        return result

    def initial_candidate(self):
        if not self.config.local_mode:
            return self.declared_candidate()
        if self.saved_path.exists():
            try:
                saved = json.loads(self.saved_path.read_text())
                if "local" in saved:
                    return saved["local"]
                if self.workspace:
                    # Adopt an unambiguous old file intact, never copy catalog rows.
                    legacy = {value["configuration"]["path"]: value for value in saved.values()
                              if isinstance(value, dict) and value.get("class_type") == "sqlite"
                              and isinstance(value.get("configuration", {}).get("path"), str)}
                    if len(legacy) == 1:
                        self.save_local_selection = True
                        return next(iter(legacy.values()))
                    if legacy:
                        self.error = "Multiple legacy local databases are saved. Choose the existing local runtime file in Settings; no database has been replaced."
                        return None
            except (OSError, ValueError):
                logger.warning("Saved runtime selection cannot be read", exc_info=True)
                self.error = "Saved runtime selection cannot be read. Configure the DataSource again."
                return None
        if self.workspace:
            return dict(display_name=self.workspace.data_source.display_name, class_type="sqlite",
                        configuration={"path": str(self.workspace.tables_path)})
        return None

    def declared_candidate(self):
        """Resolve the deployment's runtime database; its URI Secret supplies the login's password."""
        from metatables.api.app.runtime_database import RuntimeDatabaseError, declared_database
        try:
            self.declaration, candidate, self.credential_store = declared_database(self.config, self.credential_store)
        except RuntimeDatabaseError as exc:
            logger.warning("Declared runtime database is unavailable", exc_info=True)
            self.status, self.error = exc.status, str(exc)
            return None
        except RuntimeError as exc:
            logger.warning("Declared runtime database is incompatible", exc_info=True)
            self.status, self.error = "incompatible", str(exc)
            return None
        return candidate

    def close(self):
        if self.engine is not None:
            self.engine.dispose()
        if self.reader is not None:
            self.reader.dispose()
        self.reader = None
        self.resources.close()

    def configure(self, body, owner, *, validate_schema=True, inspect_database=True):
        # Validate public configuration before replacing the current candidate.
        values = RuntimeSourceInput.model_validate(body).model_dump(mode="json")
        kind = values["class_type"]
        if self.config.local_mode:
            if kind != "sqlite" or set(values["configuration"]) != {"path"}:
                raise BootstrapError("Local runtime requires one SQLite file.")
            path = Path(values["configuration"]["path"]).expanduser()
            if not path.is_absolute() or path.name == ":memory:" or path.is_dir():
                raise BootstrapError("Choose an absolute SQLite file path.")
            path = path.resolve()
            marker = _read_marker(path.with_name(path.name + ".metatables-scope.json"))
            if marker and marker != {"workspace_uid": str(self.workspace.uid), "purpose": "runtime"}:
                # Preserve the selected legacy file's runtime/source IDs and log
                # ownership. Git branches no longer define storage identity.
                saved = json.loads(self.saved_path.read_text()) if self.saved_path.exists() else {}
                known = saved.get("local") or saved.get(marker.get("workspace_uid"))
                if (marker.get("purpose") != "runtime" or not isinstance(known, dict)
                        or known.get("class_type") != "sqlite"
                        or known.get("configuration", {}).get("path") != str(path)):
                    raise BootstrapError("This file belongs to another workspace or the retired two-file layout.")
                self.workspace = replace(self.workspace, uid=UUID(marker["workspace_uid"]))
            self.workspace = replace(self.workspace, database_path=path)
            values["configuration"] = {"path": str(path)}
        else:
            from metatables.api.backend.backends.registry import engine_descriptor
            descriptor = engine_descriptor(kind)
            if kind == 'sqlite':
                raise BootstrapError('This engine does not support hosted runtime workflows.')
            parsed = parse_configuration(kind, values['configuration'])
            descriptor.catalog.validate_configuration(parsed)
            values["configuration"] = parsed.model_dump(mode="json")
        self.close()
        self.resources = ExitStack()
        self.engine = self.factory = self.backend = None
        self.candidate, self.owner = values, owner
        self.active, self.uid = False, None
        self.status, self.error, self.current = "unconfigured", None, []
        if inspect_database:
            self.inspect(validate_schema=validate_schema)

    def open_engine(self, *, create=False):
        from metatables.api.backend.backends.registry import backend_for_engine
        if self.backend is None:
            self.backend = backend_for_engine(self.candidate, self.credential_store, workspace=self.workspace)
        if self.engine is not None:
            return self.engine
        self.engine = self.backend.catalog.open_engine(self.backend.source, self.resources,
            create=create, workspace=self.workspace)
        if self.engine is not None:
            from metatables.api.backend.backends.connection_pool import limit_catalog_pool
            limit_catalog_pool(self.engine)
            self.engine.update_execution_options(metatables_binding={key: self.candidate[key] for key in ("class_type", "configuration")})
            self.factory = sessionmaker(self.engine, expire_on_commit=False)
        return self.engine

    def inspect(self, *, validate_schema=True):
        # Migration preflight defers the full schema check to upgrade_catalog.
        # Its result can also be reused for registration verification while the
        # same bootstrap lock is held. Startup and activation always check it;
        # startup's activation reuses the check startup just ran (MetaTables #55).
        self.error = None
        started = perf_counter()
        try:
            script = catalog_scripts()
            self.expected = list(script.get_heads())
            self.current = []
            engine = self.open_engine()
            if engine is None:
                self.status = "migration_required"
                return
            with engine.connect() as connection:
                catalog = inspect(connection)
                tables = set(catalog.get_table_names())
                self.current = list(MigrationContext.configure(connection, opts={"version_table": VERSION_TABLE}).get_current_heads())
                from metatables.api.backend.operations.bootstrap_migrations import validate_progress
                progress = validate_progress(connection, engine)
                if VERSION_TABLE not in tables and tables.intersection(Base.metadata.tables) and progress is None:
                    self.status = "incompatible"
                    self.error = "Existing system tables have no current MetaTables migration history. Use a fresh database for the runtime."
                    return
                try:
                    for revision in self.current:
                        if script.get_revision(revision) is None:
                            raise ValueError("Unknown revision")
                except Exception:
                    logger.warning("Database has an unsupported MetaTables migration revision", exc_info=True)
                    self.status, self.error = "incompatible", "The database has an unsupported MetaTables migration revision. Earlier development databases require recreation."
                    return
                if set(self.current) != set(self.expected):
                    self.status = "migration_required"
                    if not self.current:
                        self.require_prerequisites(connection)
                    return
                if validate_schema:
                    from metatables.api.backend.operations.catalog_schema import (
                        validate_system_schema,
                    )
                    validate_system_schema(connection, self.backend.catalog)
            self.inspect_registration()
        except (BootstrapError, CatalogConfigurationError) as exc:
            logger.warning("Runtime database is incompatible", exc_info=True)
            self.status, self.error = "incompatible", str(exc)
        except CredentialStoreError as exc:
            logger.warning("Runtime credential store is unavailable", exc_info=True)
            self.status, self.error = "unavailable", exc.message
        except Exception as exc:
            cause = log_failure("Cannot verify the selected database or its Alembic history", exc)
            self.status = "unavailable"
            self.error = (f"Cannot verify the selected database or its Alembic history ({cause}). Check configuration, "
                          "Secret access and the API's migration version. The log has the full error.")
        finally:
            logger.info("Runtime database inspection took %.3fs (status %s, schema validated: %s)",
                        perf_counter() - started, self.status, validate_schema)

    def inspect_registration(self):
        """Fresh binding and reference checks, without repeating schema/history reads."""
        self.error = None
        engine = self.engine
        with self.factory() as session:
            row = session.scalar(select(DataSource).where(DataSource.is_runtime.__eq__(True)))
            if row is None:
                self.status = "registration_required"
                with engine.connect() as connection:
                    self.require_prerequisites(connection)
            elif not self.matches(row):
                if self.config.local_mode:
                    self.status = "incompatible"
                    self.error = "The stored runtime DataSource does not match this connection."
                else:
                    # The declaration is authoritative; the deployment updates the record.
                    self.status = "registration_required"
                    self.error = "The runtime database declaration changed. The next deployment updates its registration."
            else:
                binding = RuntimeStorageBinding(str(engine.url), self.workspace, row.uid, self.candidate["configuration"])
                for registered in session.scalars(select(DataSource)):
                    binding.validate_source(registered)
                for model in (MetaTable, PhysicalOperation):
                    query = select(model.uid).where(model.data_source_uid != row.uid)
                    if model is MetaTable:
                        query = query.where(MetaTable.management_mode != "external_registered")
                    if session.scalar(query.limit(1)):
                        raise BootstrapError("Managed runtime catalog references another DataSource.")
                if session.scalar(select(MetaTable.uid).where(~MetaTable.data_source_uid.in_(select(DataSource.uid))).limit(1)):
                    raise BootstrapError("MetaTable references an unregistered DataSource.")
                self.uid = row.uid
                self.status = "ready"

    def require_prerequisites(self, connection):
        # Before any setup DDL: a database the login cannot secure must never be
        # half-initialized. A registered runtime may hold external objects.
        problems = self.backend.access.prerequisite_problems(connection)
        if problems:
            self.status = "incompatible"
            self.error = ("MetaTables cannot secure this database: " + "; ".join(problems) + ". Use a database "
                          "owned by the DataSource login, as described in DataSource database privileges.")

    def matches(self, row):
        return (row.class_type == self.candidate["class_type"]
                and row.configuration == self.candidate["configuration"]
                and row.is_default and row.storage_access_mode == "read_write" and row.status == "AVAILABLE")

    @contextmanager
    def migration_lock(self):
        engine = self.open_engine(create=True)
        with self.backend.catalog.bootstrap_lock(engine) as lock:
            yield lock

    def migrate(self, user_uid):
        if not self.candidate:
            raise BootstrapError("Configure a runtime DataSource first.")
        try:
            # Check before creating a file or scope marker: an earlier local
            # store must remain untouched even when this target is absent.
            if self.config.local_mode:
                with bootstrap_phase("local_preflight"):
                    self.inspect(validate_schema=False)
                if self.status not in {"migration_required", "registration_required", "ready"}:
                    raise BootstrapError(self.error or "The selected database cannot be migrated.")
            with ExitStack() as locks:
                with bootstrap_phase("lock_wait"):
                    lock = locks.enter_context(self.migration_lock())
                with bootstrap_phase("locked_preflight"):
                    self.inspect(validate_schema=False)
                if self.status not in {"migration_required", "registration_required", "ready"}:
                    raise BootstrapError(self.error or "The selected database cannot be migrated.")
                previous = sorted(self.current)
                self.status = "migrating"
                with bootstrap_phase("catalog_migrations"):
                    upgrade_catalog(self.engine)
                # The registry is used only after Alembic created/upgraded it.
                with self.factory() as session:
                    with bootstrap_phase("runtime_registration"):
                        row = session.scalar(select(DataSource).where(DataSource.is_runtime.__eq__(True)))
                        if row is None:
                            if session.scalar(select(DataSource.uid).where(DataSource.is_default.__eq__(True))):
                                raise BootstrapError("An existing default requires explicit reconciliation before runtime registration.")
                            row = DataSource(uid=self.workspace.data_source.uid if self.workspace else uuid4(),
                                created_by_user_uid=user_uid, **self.candidate, is_runtime=True,
                                is_default=True, status="AVAILABLE", storage_access_mode="read_write")
                            session.add(row)
                        elif not self.matches(row):
                            if self.config.local_mode:
                                raise BootstrapError("The existing runtime registration cannot be replaced by this configuration or caller.")
                            # Same database, new declared connection (host, login Secret, TLS).
                            row.class_type, row.configuration = self.candidate["class_type"], self.candidate["configuration"]
                            row.is_default, row.status, row.storage_access_mode = True, "AVAILABLE", "read_write"
                        from metatables.api.backend.backends.registry import backend_for
                        session.flush()
                    if not self.config.local_mode:
                        with bootstrap_phase("namespace_owners"):
                            self.namespace_owners = resolve_owners(session)
                    with bootstrap_phase("security_reconciliation"):
                        backend_for(replace(self.backend.source, uid=row.uid)).access.initialize(
                            session, revisions=self.expected)
                    with bootstrap_phase("credential_store"):
                        credentials = bind_store(self.credential_store, session, user_uid)
                        if hasattr(credentials, "initialize"):
                            credentials.initialize()
                    with bootstrap_phase("registration_commit"):
                        # Commit only while the lock is still held (MetaTables #65).
                        lock.check()
                        session.commit()
                # upgrade_catalog already verified the complete system schema.
                # Recheck registration before releasing the lock, without
                # repeating every table/column/index/constraint lookup.
                self.current = list(self.expected)
                with bootstrap_phase("registration_verification"):
                    self.inspect_registration()
                if self.status != "ready":
                    raise BootstrapError(self.error or "Migration finished but the runtime is not ready.")
        except (BootstrapError, CatalogConfigurationError) as exc:
            self.inspect()
            if isinstance(exc, CatalogConfigurationError):
                self.status, self.error = "incompatible", str(exc)
                raise BootstrapError(self.error) from exc
            raise
        except Exception as exc:
            self.inspect()
            if isinstance(exc, CredentialStoreError):
                self.error = exc.message
                raise BootstrapError(exc.message) from exc
            from metatables.api.backend.backends.contracts import SQLExecutionError
            if isinstance(exc, SQLExecutionError):
                self.error = f"Database access setup failed ({exc.code}). Check the DataSource password Secret and database permissions, then retry setup."
                raise BootstrapError(self.error) from exc
            if privilege_error := insufficient_privilege(exc):
                self.error = (f"Database setup failed: {privilege_error}. The DataSource login must own the runtime "
                              "database and every object in it; see the DataSource database privileges.")
                raise BootstrapError(self.error) from exc
            cause = log_failure("MetaTables migration or registration failed", exc)
            self.error = (f"MetaTables migration or registration failed ({cause}). The runtime was not activated; "
                          "inspect the database before retrying. The log has the full error.")
            raise BootstrapError(self.error) from None
        return previous

    def persist_selection(self):
        from metatables.api.app.runtime_control import write_state
        self.saved_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_state(self.saved_path, {"local": self.candidate})

    def destroy_local(self, request, path, user_uid):
        import fcntl

        from metatables.api.app.runtime_control import write_state
        from metatables.api.backend.integrations.local_workspace import local_store_files

        if not self.config.local_mode or self.workspace is None:
            raise BootstrapError("Database destruction is available only in Local mode.")
        if not self.candidate or path != self.candidate["configuration"]["path"]:
            raise BootstrapError("The selected local database changed. Reload Settings before destruction.")
        try:
            with ExitStack() as stack:
                target = self.workspace.database_path
                if target.parent.exists():
                    descriptor = os.open(str(target) + ".bootstrap.lock",
                                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                    stream = stack.enter_context(os.fdopen(descriptor, "a"))
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as error:
                        raise BootstrapError("Another local initialization is in progress. Retry when it finishes.") from error
                files = local_store_files(self.workspace)
                saved = json.loads(self.saved_path.read_text()) if self.saved_path.exists() else {}
                if "local" in saved:
                    del saved["local"]
                    write_state(self.saved_path, saved)
                # Admission is drained before closing pools or deleting files.
                self.close()
                self.resources = ExitStack()
                self.engine = self.factory = None
                self.active, self.uid, self.owner = False, None, user_uid
                self.current, self.error = [], None
                self.status = "migration_required"
                request.app.state.runtime = replace(request.app.state.runtime,
                    data_sources=None, binding=RuntimeStorageBinding())
                from metatables.local.run_logs import destroy_store
                destroy_store(target, str(self.workspace.uid))
                for file in files:
                    file.unlink(missing_ok=True)
                self.inspect()
        except BootstrapError:
            raise
        except RuntimeError as exc:
            raise BootstrapError(str(exc)) from exc
        except Exception as exc:
            cause = log_failure("Unable to finish local database destruction", exc)
            message = f"Unable to finish local database destruction ({cause}). Check file access and retry."
            if not self.active:
                self.status = "unavailable"
                self.error = message
            raise BootstrapError(message) from None

    def activate(self, request, user_uid=None, *, persist=True, inspected=False):
        # ``inspected``: the caller fully inspected this candidate just before,
        # as startup does right after configure(). Every other activation checks.
        if not inspected:
            self.inspect()
        if self.status != "ready":
            raise BootstrapError(self.error or "Run MetaTables migrations before selecting this DataSource.")
        from metatables.api.backend.integrations.catalog_data_sources import RuntimeSourceRow
        with self.factory() as session:
            row = session.get(DataSource, self.uid)
            self.owner = row.created_by_user_uid
            # inspect() just verified this row against the candidate (MetaTables #106).
            runtime_row = RuntimeSourceRow.of(row)
        if self.workspace:
            _bind_file(Path(self.candidate["configuration"]["path"]),
                       workspace_uid=self.workspace.uid, purpose="runtime")
        if self.config.local_mode and (persist or self.save_local_selection):
            try:
                self.persist_selection()
                self.save_local_selection = False
            except Exception as exc:
                cause = log_failure("Unable to save runtime selection", exc)
                raise BootstrapError(f"Unable to save runtime selection ({cause}). The database is initialized "
                                     "but was not activated.") from None
        binding = RuntimeStorageBinding(catalog_url=str(self.engine.url), workspace=self.workspace,
                                        source_uid=self.uid, source_configuration=self.candidate["configuration"])
        from sqlalchemy import create_engine

        from metatables.api.backend.integrations.catalog_data_sources import (
            CatalogDataSourceProvider,
        )
        if self.reader is not None:
            self.reader.dispose()
        self.reader = self.backend.catalog.open_reader(self.backend.source, self.resources)
        state = request.app.state.runtime
        identity = replace(state.identity, workspace=self.workspace) if self.workspace else state.identity
        request.app.state.runtime = replace(state, identity=identity, binding=binding,
            data_sources=CatalogDataSourceProvider(sessionmaker(self.reader, expire_on_commit=False), self.credential_store,
                                                   binding=binding, runtime_row=runtime_row),
            credential_store=self.credential_store)
        self.active = True


def resolve_owners(session):
    """Record the owning branch of each existing namespace that resolves to one, reading
    its creators from the platform as this Job (ADR 0029, #182). An owner recorded here
    reaches the database in this deployment's security step."""
    from metatables.api.backend.integrations.platform_principals import recorded_branch
    from metatables.api.backend.operations.namespace_owners import resolve_namespace_owners
    from metatables.api.backend.persistence.models import SQLSecurityState
    report = resolve_namespace_owners(session, recorded_branch)
    state = session.get(SQLSecurityState, 1)
    if report["resolved"] and state is not None:
        state.pending = True
    return report


def report_owners(session):
    """The namespaces with no owning branch and why, for the security check; it records
    nothing (#182)."""
    from metatables.api.backend.integrations.platform_principals import recorded_branch
    from metatables.api.backend.operations.namespace_owners import resolve_namespace_owners
    return resolve_namespace_owners(session, recorded_branch, apply=False)


def deploy_runtime_database(user_uid):
    """The deployment gate: verify, migrate and register the declared runtime database.

    The workflow's migration Job runs this from the candidate image before the
    API rolls out, every time; any failure blocks the rollout. It sets up access
    only as far as the new release needs (a rotated password, pending changes, a
    full check after system migrations); outside drift is the daily check's.
    """
    from metatables.api.app.configuration import DEPLOYMENT_CONFIGURATION
    from metatables.api.app.runtime import RuntimeConfig
    target = RuntimeBootstrap(RuntimeConfig(local_mode=False, configuration_path=DEPLOYMENT_CONFIGURATION), None)
    try:
        with bootstrap_phase("candidate_resolution"):
            candidate = target.initial_candidate()
            if candidate is None:
                raise BootstrapError(target.error)
        target.configure(candidate, user_uid, validate_schema=False, inspect_database=False)
        with bootstrap_phase("deployment_migration"):
            previous = target.migrate(user_uid)
        revisions = sorted(target.current)
        status = "initialized" if not previous else "upgraded" if previous != revisions else "up_to_date"
        return dict(status=status, previous_revisions=previous, revisions=revisions, data_source_uid=str(target.uid),
                    namespace_owners=target.namespace_owners)
    finally:
        target.close()


def check_runtime_security(trigger="schedule"):
    """The daily security check Job, which the Admin can also start (ADR 0023).

    It holds the bootstrap lock, so it waits for a running migration, and skips
    while the declared database still awaits this image's migrations: a run that
    lands mid-rollout never checks one release's catalog with another's rules.
    Any other state that is not ready fails the run.
    """
    from metatables.api.app.configuration import DEPLOYMENT_CONFIGURATION
    from metatables.api.app.runtime import RuntimeConfig
    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.integrations.platform_principals import caller_deleted
    from metatables.api.backend.operations.security_check import run_security_check
    target = RuntimeBootstrap(RuntimeConfig(local_mode=False, configuration_path=DEPLOYMENT_CONFIGURATION), None)
    try:
        candidate = target.initial_candidate()
        if candidate is None:
            raise BootstrapError(target.error)
        target.configure(candidate, None, validate_schema=False, inspect_database=False)
        engine = target.open_engine()
        if engine is None:
            return dict(status="skipped", reason="migration_required")
        with target.backend.catalog.bootstrap_lock(engine):
            target.inspect(validate_schema=False)
            if target.status == "migration_required":
                return dict(status="skipped", reason="migration_required")
            if target.status != "ready":
                raise BootstrapError(target.error or f"The runtime database is {target.status}.")
            access = backend_for(replace(target.backend.source, uid=target.uid)).access
            with bootstrap_phase("security_check"), target.factory() as session:
                record = run_security_check(session, access, trigger=trigger, revisions=target.current,
                                            namespace_owners=report_owners, caller_deleted=caller_deleted)
        return dict(status=record["outcome"], statements=record["statements"], revisions=sorted(target.current),
                    namespace_owners=record.get("namespace_owners"), callers=record.get("callers"),
                    retired_roles=record.get("retired_roles"))
    finally:
        target.close()


@contextmanager
def declared_target():
    """The deployment's runtime database with its engine, not connected to yet."""
    from metatables.api.app.configuration import DEPLOYMENT_CONFIGURATION
    from metatables.api.app.runtime import RuntimeConfig
    target = RuntimeBootstrap(RuntimeConfig(local_mode=False, configuration_path=DEPLOYMENT_CONFIGURATION), None)
    try:
        candidate = target.initial_candidate()
        if candidate is None:
            raise BootstrapError(target.error)
        target.configure(candidate, None, inspect_database=False)
        target.open_engine()
        yield target
    finally:
        target.close()


@contextmanager
def declared_runtime():
    """The deployment's runtime database, open and ready, for a Job. None while it still
    awaits this image's migrations; any other state that is not ready raises."""
    with declared_target() as target:
        target.inspect(validate_schema=False)
        if target.status not in ("ready", "migration_required"):
            raise BootstrapError(target.error or f"The runtime database is {target.status}.")
        yield target if target.status == "ready" else None


def own_read_login(target):
    """A read-only PostgreSQL URL for the platform User this process runs as.

    The roles its branch was granted decide what it sees, as for any other caller (ADR
    0007). The URL holds the login's password: never log it.
    """
    from metatables.api.app.runtime import resolve_sdk_user_identity
    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.domain.permission_rules import TrustedActorFacts
    from metatables.api.backend.integrations.platform_principals import recorded_branch
    if target.candidate["class_type"] not in ("postgresql", "timescale_db"):
        raise BootstrapError("Only PostgreSQL gives a caller a login of its own to connect with.")
    user_uid = resolve_sdk_user_identity().user_uid
    workload, branch = recorded_branch(user_uid)
    actor = TrustedActorFacts(user_uid=user_uid, user_active=True, active_team_uids=frozenset(),
                              check_workload=lambda: workload, check_branch=lambda _: branch)
    access = backend_for(replace(target.backend.source, uid=target.uid)).access
    with target.factory() as session:
        login = access.admit_committed(session, actor, write=False)
        session.rollback()
    settings = access.source.connection
    return URL.create("postgresql", username=login.role, password=login.password, host=settings.host,
                      port=settings.port, database=settings.database_name,
                      query={"sslmode": settings.ssl_mode}).render_as_string(hide_password=False)


router = APIRouter(prefix="/runtime-bootstrap", tags=["Runtime bootstrap"])


def manager(request):
    value = request.app.state.runtime.bootstrap
    if value is None:
        raise HTTPException(503, "Runtime bootstrap is unavailable.")
    return value


@contextmanager
def mutation(request, caller):
    value = manager(request)
    if not value.lock.acquire(blocking=False):
        raise HTTPException(409, "Runtime configuration is already in progress.")
    try:
        control = request.app.state.runtime_control
        control.begin()
        try:
            if value.active:
                from metatables.api.app.runtime_control import unfinished_work
                with value.factory() as session:
                    if unfinished_work(session):
                        raise HTTPException(409, "Finish updates, migrations and physical operations before reconfiguring the runtime.")
            yield value
        finally:
            control.cancel()
    except BootstrapError as exc:
        raise HTTPException(409, str(exc)) from exc
    finally:
        value.lock.release()


def settings_managed(request):
    if not request.app.state.runtime.config.local_mode:
        from metatables.api.app.runtime_database import DEPLOYMENT_MANAGED
        raise HTTPException(409, DEPLOYMENT_MANAGED)


@router.post("/configure/", response_model=RuntimeBootstrapDescriptor)
def configure(body: RuntimeSourceInput, request: Request, caller: AdmittedCaller = Depends(require_admin)):
    settings_managed(request)
    with mutation(request, caller) as value:
        try:
            value.configure(body, caller.user_uid)
        except BootstrapError:
            raise
        except Exception as exc:
            raise BootstrapError("Invalid runtime DataSource configuration.") from exc
        request.app.state.runtime = replace(request.app.state.runtime, data_sources=None, binding=RuntimeStorageBinding())
        return value.descriptor(caller.user_uid, is_admin=caller.is_admin)


@router.post("/migrate/", response_model=RuntimeBootstrapDescriptor)
def migrate(request: Request, caller: AdmittedCaller = Depends(require_admin)):
    settings_managed(request)
    with mutation(request, caller) as value:
        value.active = False
        request.app.state.runtime = replace(request.app.state.runtime, data_sources=None, binding=RuntimeStorageBinding())
        value.migrate(caller.user_uid)
        value.activate(request, caller.user_uid)
        return value.descriptor(caller.user_uid, is_admin=caller.is_admin)


@router.post("/activate/", response_model=RuntimeBootstrapDescriptor)
def activate(request: Request, caller: AdmittedCaller = Depends(require_admin)):
    settings_managed(request)
    with mutation(request, caller) as value:
        value.activate(request, caller.user_uid)
        return value.descriptor(caller.user_uid, is_admin=caller.is_admin)


@router.post("/destroy-local/", response_model=RuntimeBootstrapDescriptor)
def destroy_local(body: DestroyLocalInput, request: Request, caller: AdmittedCaller = Depends(require_admin)):
    if not request.app.state.runtime.config.local_mode:
        raise HTTPException(403, "Database destruction is available only in Local mode.")
    with mutation(request, caller) as value:
        value.destroy_local(request, body.path, caller.user_uid)
        return value.descriptor(caller.user_uid, is_admin=caller.is_admin)
