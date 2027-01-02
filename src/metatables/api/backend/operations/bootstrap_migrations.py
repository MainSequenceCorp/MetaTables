"""Durable, single-database bootstrap recovery shared by all backends.

Transactional engines commit the schema and progress together. For engines whose
DDL commits implicitly, every mutation has a durable intent and acknowledged
postcondition. A lost acknowledgement is deliberately a repair condition: the
service never guesses whether a data-changing step committed.
"""

import json
import logging
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.sql.ddl import DDLElement
from sqlalchemy.sql.dml import Delete, Insert, Update

from metatables.api.backend.backends.contracts import CatalogConfigurationError
from metatables.api.backend.operations.bootstrap_timing import bootstrap_phase

logger = logging.getLogger("metatables.bootstrap")

PROGRESS_TABLE = "metatables_bootstrap_progress"
VERSION_TABLE = "metatables_catalog_version"
progress = sa.Table(
    PROGRESS_TABLE,
    sa.MetaData(),
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("format_version", sa.Integer, nullable=False),
    sa.Column("record", sa.JSON, nullable=False),
)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def binding_fingerprint(engine):
    identity = engine.get_execution_options().get("metatables_binding")
    if identity is None:
        url = engine.url
        identity = dict(
            driver=url.get_backend_name(),
            host=url.host,
            port=url.port,
            database=url.database,
            user=url.username,
        )
    return digest(identity)


def revisions(connection):
    return list(
        MigrationContext.configure(
            connection, opts={"version_table": VERSION_TABLE}
        ).get_current_heads()
    )


def read_progress(connection):
    inspector = sa.inspect(connection)
    if not inspector.has_table(PROGRESS_TABLE):
        return None
    if {c["name"] for c in inspector.get_columns(PROGRESS_TABLE)} != {
        "id",
        "format_version",
        "record",
    }:
        raise CatalogConfigurationError("bootstrap_progress_schema_incompatible")
    from metatables.api.backend.backends.registry import engine_descriptor

    catalog = engine_descriptor(connection.dialect.name).catalog
    columns = {c["name"]: c for c in inspector.get_columns(PROGRESS_TABLE)}
    if inspector.get_pk_constraint(PROGRESS_TABLE).get("constrained_columns") != ["id"] or any(
        columns[c.name]["nullable"] != c.nullable
        or not catalog.column_type_matches(c.type, columns[c.name]["type"], connection.dialect)
        for c in progress.columns
    ):
        raise CatalogConfigurationError("bootstrap_progress_schema_incompatible")
    rows = connection.execute(sa.select(progress)).mappings().all()
    if not rows:
        return None
    if len(rows) != 1 or rows[0]["id"] != 1 or rows[0]["format_version"] != 1:
        raise CatalogConfigurationError("bootstrap_progress_version_incompatible")
    return rows[0]["record"]


def validate_progress(connection, engine):
    record = read_progress(connection)
    if record and record["status"] != "complete":
        if record["binding"] != binding_fingerprint(engine):
            raise CatalogConfigurationError("bootstrap_binding_changed_repair_required")
        if any(step["status"] == "intent" for step in record["steps"].values()):
            raise CatalogConfigurationError("bootstrap_step_outcome_unknown_repair_required")
    return record


def save(connection, record):
    connection.execute(
        progress.update()
        .where(progress.c.id == 1)
        .values(record=record)
        .execution_options(_bootstrap_progress=True)
    )


def object_state(connection, name):
    """Complete physical definition supplied by the selected catalog adapter."""
    from metatables.api.backend.backends.registry import engine_descriptor

    return engine_descriptor(connection.dialect.name).catalog.schema_object_state(connection, name)


@contextmanager
def record_steps(connection, record):
    busy = False
    pending = None
    occurrences = {}

    def before(conn, clause, multiparams, params, options):
        nonlocal busy, pending
        if (
            busy
            or options.get("_bootstrap_progress")
            or not isinstance(clause, (DDLElement, Insert, Update, Delete))
        ):
            return clause, multiparams, params
        element = getattr(clause, "element", None)
        table = getattr(element, "table", None)
        if table is None and isinstance(element, sa.Table):
            table = element
        if table is None:
            table = getattr(clause, "table", None)
        name = getattr(table, "name", None) or getattr(clause, "table_name", None)
        if name in (PROGRESS_TABLE, VERSION_TABLE):
            return clause, multiparams, params
        busy = True
        try:
            statement = str(clause.compile(dialect=conn.dialect))
            checkpoint = tuple(sorted(revisions(conn)))
            identity = (checkpoint, statement)
            position = occurrences.get(identity, 0)
            occurrences[identity] = position + 1
            key = digest((checkpoint, statement, position))
            old = record["steps"].get(key)
            if old:
                if old["status"] != "applied":
                    raise CatalogConfigurationError(
                        "bootstrap_step_outcome_unknown_repair_required"
                    )
                # Later acknowledged steps on the same object may supersede its
                # earlier definition. Verify the latest known postcondition.
                latest = next(
                    (
                        record["steps"][k]
                        for k in reversed(record["order"])
                        if record["steps"][k]["object"] == name and record["steps"][k]["ddl"]
                    ),
                    old,
                )
                if latest["ddl"] and object_state(conn, name) != latest["after"]:
                    raise CatalogConfigurationError("bootstrap_schema_drift_repair_required")
                pending = None
                return sa.select(sa.literal_column("1")), (), {}
            if not name:
                raise CatalogConfigurationError("bootstrap_unjournaled_operation_rejected")
            record["steps"][key] = dict(
                status="intent",
                object=name,
                ddl=isinstance(clause, DDLElement),
                before=object_state(conn, name),
                after=None,
            )
            record["order"].append(key)
            save(conn, record)
            pending = key
            return clause, multiparams, params
        finally:
            busy = False

    def after(conn, clause, multiparams, params, options, result):
        nonlocal busy, pending
        if busy or pending is None or options.get("_bootstrap_progress"):
            return
        if not isinstance(clause, (DDLElement, Insert, Update, Delete)):
            return
        busy = True
        try:
            step = record["steps"][pending]
            step["after"] = object_state(conn, step["object"]) if step["ddl"] else None
            step["status"] = "applied"
            save(conn, record)
            pending = None
        finally:
            busy = False

    sa.event.listen(connection, "before_execute", before, retval=True)
    sa.event.listen(connection, "after_execute", after)
    try:
        yield
    except sa.exc.DBAPIError as error:
        # A rejected DDL statement may be retried only when the connection
        # survives and inspection proves that its object is still unchanged.
        # Lost acknowledgements and data mutations remain unknown outcomes.
        if pending is not None and not error.connection_invalidated:
            step = record["steps"][pending]
            if step["ddl"] and object_state(connection, step["object"]) == step["before"]:
                del record["steps"][pending]
                record["order"].remove(pending)
                save(connection, record)
        raise
    finally:
        sa.event.remove(connection, "before_execute", before)
        sa.event.remove(connection, "after_execute", after)


def run_catalog_migrations(engine, config):
    from metatables.api.backend.backends.registry import engine_descriptor

    catalog = engine_descriptor(engine.dialect.name).catalog
    script = ScriptDirectory.from_config(config)
    target = sorted(script.get_heads())
    root = Path(script.dir).parents[0]
    sources = list(Path(script.dir).rglob("*.py")) + [
        root / "backends" / name
        for name in ("catalog_ddl.py", "catalog_types.py", "catalog.py", "hosted.py")
    ]
    sources += [
        Path(__file__),
        root / "operations/catalog_schema.py",
        root / "persistence/models.py",
    ]
    files = {str(p.relative_to(root)): sha256(p.read_bytes()).hexdigest() for p in sources}
    plan = digest(dict(files=files, target=target))
    # The caller owns the outer bootstrap lock, including runtime registration.
    with engine.begin() as connection:
        catalog.initialize_namespace(connection)
        record = validate_progress(connection, engine)
        current = sorted(revisions(connection))
        # A completed journal is history, not an operation to restart. Matching
        # heads still require fresh physical validation; incomplete journals must
        # pass through the existing recovery and plan-identity checks below.
        if current == target and record and record["status"] == "complete":
            from metatables.api.backend.operations.catalog_schema import validate_system_schema

            with bootstrap_phase("system_schema_validation"):
                validate_system_schema(connection, catalog)
            logger.info("System migrations unchanged; validated %s heads without journal writes", len(target))
            return
        if not current and record is None:
            from metatables.api.backend.persistence.models import Base

            if set(sa.inspect(connection).get_table_names()).intersection(Base.metadata.tables):
                raise CatalogConfigurationError("unversioned_system_schema_repair_required")
        if record is None or record["status"] == "complete":
            # A migration that cannot run on this catalog says so before the journal names
            # this build: the previous one must still be able to run and correct it.
            for revision in script.iterate_revisions(target, current or "base"):
                if preflight := getattr(revision.module, "preflight", None):
                    preflight(connection)
        progress.create(connection, checkfirst=True)
        if record and record["status"] != "complete" and record["plan"] != plan:
            raise CatalogConfigurationError("bootstrap_migration_plan_changed_repair_required")
        if record is None or record["status"] == "complete":
            record = dict(
                binding=binding_fingerprint(engine),
                plan=plan,
                start=current,
                target=target,
                status="running",
                steps={},
                order=[],
            )
            if connection.execute(sa.select(progress.c.id)).first() is None:
                connection.execute(progress.insert().values(id=1, format_version=1, record=record))
            else:
                save(connection, record)
    with catalog.migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        if catalog.transactional_ddl:
            with bootstrap_phase("alembic_upgrade"):
                command.upgrade(config, "head")
        else:
            with record_steps(connection, record), bootstrap_phase("alembic_upgrade"):
                command.upgrade(config, "head")
        from metatables.api.backend.operations.catalog_schema import validate_system_schema

        with bootstrap_phase("system_schema_validation"):
            validate_system_schema(connection, catalog)
        if sorted(revisions(connection)) != target:
            raise CatalogConfigurationError("bootstrap_target_revision_not_reached")
        record["status"] = "complete"
        save(connection, record)
