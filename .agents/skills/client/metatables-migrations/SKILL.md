---
name: metatables-migrations
description: "Create and evolve managed application tables through Alembic migration providers with the installed MetaTables Python client. Covers provider scope, scaffolding, offline revisions, approved API-side execution, and reservation or finalization failures. Excludes API catalog migrations, client-library implementation, API/server changes and repository tooling."
---

# MetaTables client application migrations

## Client scope

Apply this skill to applications that consume the installed `metatables` Python
client. It covers application-facing models and workflows. Client-library
implementation, this repository's development/release tooling, and API internals
have separate ownership.

In a copied skill, resolve the `docs/` and `examples/` paths below relative to
this skill's `references/` directory. The client CLI bundles the matching version's
guides and examples there, including their linked documents. In the MetaTables
source checkout, read the same paths from the repository root.

For application development and mutation tests, use the
[local development skill](../metatables-local-development/SKILL.md) to select and
verify local SQLite before writing, then return to the intended environment after
verification within the requested scope.

Read `docs/client/define-and-migrate-tables.md`,
`docs/concepts/table-contracts-and-lifecycle.md`, and the tested
`examples/tables.py`. Managed authoring is migration-first: define SQLAlchemy
models, select a provider, author a revision, then let the API apply it and
finalize the catalog bindings. Use the
[table skill](../metatables-meta-tables/SKILL.md) for contract design.

Check `docs/reference/capabilities.md` and `metatables migrations --help` before
promising a command. The API's own catalog migrations are a separate history that
an admin runs from Settings; see `docs/operations/catalog-migrations.md`. They
are not application-provider revisions.

## Source and runtime context

- The API selects its active runtime DataSource. Do not accept a caller-supplied
  DataSource, database URL, revision path, or branch override.
- Git source facts come from the current checkout through the SDK. Do not ask the
  user to choose a branch or environment for a migration.
- An explicit `METATABLES_API_URL` selects an API endpoint, not a branch or a
  storage binding. See `docs/client/installation-and-connection.md`.
- Provider aliases are API deployment configuration, not Python import paths
  supplied by a request.

## Author the migration

1. Define the SQLAlchemy models with stable, application-prefixed physical names.
2. Identify one provider module, migration namespace, target `MetaData`, model
   registry, and prefixed Alembic version-table binding.
3. Keep provider scope explicit. Do not scan all imported models or installed
   packages.
4. Scaffold only when the application has no provider yet:

   ```bash
   metatables migrations scaffold \
     --package ledger \
     --module ledger.migrations \
     --namespace ledger \
     --base ledger.tables:Base \
     --metadata ledger.tables:Base.metadata
   ```

5. Edit the generated `registry.py` so it returns exactly the models owned by
   that migration stream. Scaffolding alone selects no models and creates no
   tables.
6. Create and review an offline Alembic revision:

   ```bash
   metatables migrations revision \
     --provider ledger.migrations:migration \
     --no-autogenerate \
     --message "create ledger"
   ```

Use `--source-root` and `--code-repository-root` when the application does not
use the default `src/` layout. Keep applied revisions immutable; add a new
revision for every later schema change.

## Execute through the approved runtime

Direct client-side Alembic execution, `current`, `downgrade`, migration
connections and database autogeneration are unsupported. `--sqlalchemy-url` does
not bypass that boundary. The supported upgrade command executes inside the API.
After verifying Local mode and the selected DataSource, use:

```bash
metatables --local migrations upgrade --provider ledger
```

`ledger` is the approved alias, not a Python provider reference. Only `head` is
supported. The global `--local` selects the running project's API connection;
inspect runtime status because Admin can switch that API to Hosted.

The API applies a provider through `POST /application-migrations/upgrade/`, which
accepts only an alias listed in its `application_migration_providers`. The
deployment must already install the reviewed provider code. The API reserves the
provider's catalog rows, runs Alembic to the provider head, and finalizes the
physical bindings. The caller needs Writer access to every existing provider
table and cannot upload revisions, choose a database or target revision, or
downgrade. See `docs/api/tables-and-migrations.md`.

Use the application's tested setup entry point when one exists;
`examples/scripts/setup_metatables.py` and `docs/client/tutorial.md` show the
pattern. Do not replace it with direct model registration or an undocumented
request body.

## Lifecycle invariants

- Provider tables and the Alembic registry are `platform_managed` +
  `alembic_managed`.
- Reservation precedes physical migration; reconciliation moves catalog rows
  from `reserved` to `active`.
- The registry is the provider root and has no parent. Provider tables bind to
  that registry.
- Physical identity is DataSource UID + physical schema + physical table name.
  A logical identifier or contract hash does not replace it. See
  `docs/concepts/identity-and-scope.md`.
- Repeated setup reuses compatible bindings and applied revision history.
- `.register()` is lifecycle plumbing, not the ordinary way to create an
  application table. External registration cannot stand in for a managed
  migration registry.

## Failure handling

Read `docs/operations/recovery-and-observability.md`.

- If provider loading fails, verify the import path, model registry, metadata,
  version-table binding, and installed `metatables` version.
- If reservation fails, compare provider scope and physical identities before
  changing code. Do not create a second catalog row for the same table.
- If Alembic succeeds but finalization fails, physical DDL may already be
  committed. Inspect every per-table result and the actual schema before
  retrying.
- Treat an uncertain journal outcome as reconciliation work. Do not blindly
  retry, stamp, downgrade, cascade-delete, or register around it.
- Destructive catalog deletion is not migration recovery and never bypasses
  schema-management protection.

## Validation

Verify provider scope, revision content, the approved-provider configuration,
repeat execution, and final active bindings. Report separately what was checked
offline and what was exercised against a configured API.
