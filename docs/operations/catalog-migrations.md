# Catalog migrations

The API catalog schema lives in `api.backend.persistence.models`; its immutable
Alembic revision chain is packaged under `api.backend.migrations`. These revisions
evolve catalog records and relationships, not user application tables.

Set `METATABLES_CATALOG_DATABASE_URL` to the intended PostgreSQL catalog. Local startup automatically selects and upgrades its branch-scoped SQLite catalog
with `metatables serve --local`. Operators can also run the packaged Alembic environment directly:

```python
from importlib import import_module
from pathlib import Path
from alembic import command
from alembic.config import Config

config = Config()
config.set_main_option(
    "script_location",
    str(Path(import_module("api.backend.migrations").__file__).parent),
)
command.upgrade(config, "head")
```

Choose and back up the catalog before applying an upgrade. Never substitute a
physical application DataSource URL for the catalog URL. Production catalog engine
creation uses PostgreSQL in hosted mode and SQLite in local mode. Both execute
the same revision history.

Add a new revision for a catalog schema change. Preserve revision IDs and applied
revision files. Test both a fresh catalog and the intended upgrade path. Catalog
migration success does not migrate a user's physical tables; those use the
[application provider workflow](../client/define-and-migrate-tables.md).

## Upgrade to catalog-wide identities

Revision `0011_remove_environment` removes the former platform scope columns and
policy table. Namespace names, nonempty table identifiers, and operation
idempotency keys become unique in the connected catalog. Before any mutation,
the migration checks each stronger key. If it reports duplicates, explicitly
resolve their identities or separate the catalogs, then retry; records and grants
are never merged automatically. Back up the catalog before resolving conflicts.

Effective deletion protection is preserved on each affected table. Existing
resource UIDs, grants, links, physical data and operation history remain intact.
The migration is transactional on PostgreSQL and SQLite. Use the packaged
migration entry point so SQLite table rebuilds cannot cascade into child rows.
Reversal cannot reconstruct the removed scope and is deliberately unsupported.

## Upgrade DataSource engine registrations

Revision `0013_database_source_engines` expands the source engine constraint to
accept `mysql` and `mssql`. Existing registrations, UIDs, configurations and the
single-default index are preserved. It does not connect to or change any physical
database. Upgrade the catalog before using the new engine choices in Admin or the
API. Downgrade refuses to run while MySQL or MSSQL registrations exist; it never
silently deletes them.
