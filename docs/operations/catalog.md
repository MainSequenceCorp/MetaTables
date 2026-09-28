# Independent catalog operation

The catalog is a separate PostgreSQL database owned by the MetaTables service.
It is not the Django catalog and it is not any physical DataSource holding
table contents. [ADR 0002](../adr/0002-independent-catalog.md) describes the
ownership and identity choices. The application has no default catalog URL:
the operator must provide `METATABLES_CATALOG_DATABASE_URL` through secret
configuration. The URL must point only to the intended independent catalog.
The runtime engine factory refuses non-PostgreSQL URLs. Its SQLite exception
requires an explicit test-only flag, and importing the package opens no
connection. The Alembic environment also requires the catalog URL; it has no
fallback to the Django database.

Nine Alembic revisions create the independent catalog: core tables and
projections; update nodes/details/runs/dependencies; direct MetaTable grants;
additive Namespace grants; local labels; and the physical-operation journal.
Revision 0007 permits backend-managed platform tables to remain reserved until
their external DDL succeeds.
Revision 0008 adds local Organization and Team membership for MetaTables
authorization. It reads no Django directory records.
Revision 0009 records the current or latest execution-run UID, preventing a
historical run from ending another run's active execution or receiving a false
idempotent completion response.
No revision reads or migrates Django TS records or performs physical DataSource
DDL.
A clean install is performed with:

```text
alembic -c alembic.ini upgrade head
```

The Alembic files now live under `api/backend/migrations/`, and package-data
configuration includes the migration template and revisions. A locally built
wheel contains these assets and imports from the wheel; a clean isolated
installation and runtime migration from that wheel remain a later gate.

The revisions' downgrades are deliberately disabled because dropping catalog
tables would discard registrations, grants, labels, or recovery history. Backup and restore must
be planned before production deployment. SQLite is used only for isolated
contract and clean-migration tests; PostgreSQL integration and operational
recovery tests remain pending.

The internal catalog repository flushes changes inside a caller-owned SQL
transaction. A successful catalog commit is not proof that physical DDL has
run. The [operation journal](../../api/backend/persistence/physical_operations.py)
now records a scoped, idempotent plan and transitions through `planned`,
`running`, `applied`, `failed`, or `reconciliation_required`. A running operation
with an unknown external outcome requires explicit physical inspection before
it can be resolved; it cannot be blindly retried. A definite failure uses a
short machine error code rather than storing a raw exception or credential.
Journal rows retain Organization, Environment, and DataSource UIDs if their
MetaTable registration is deleted. The internal [PostgreSQL table-creation use case](postgresql_table_creation.md) now checks local edit grants and an injected application operation rule, records planned/running/applied or failure/reconciliation state, and executes DDL on a DataSource. It has no HTTP route. Local membership provisioning, complete operation rules, recovery, and other physical operations remain Stage 1 work.

On 2026-09-27, the dedicated local `metatables_stage1` catalog was upgraded from `0006_physical_ops` to `0007_backend_reservation`. Guarded two-database integration tests passed after the upgrade; post-test catalog MetaTable and operation-journal row counts were zero. This local database is not a deployed release catalog.

On 2026-09-27, a separate uniquely named disposable local PostgreSQL database
was created empty and upgraded to `0008_local_actor_membership`. The resulting
23 tables included every SQLAlchemy model table, and the database was removed
after inspection. The SQLite clean-migration test also passed. These checks
establish the fresh-install catalog path; deployed backup, restore, and
release configuration remain operational gates.

On 2026-09-27, the local `metatables_stage1` catalog was verified at revision
0008 with zero active updates and zero MetaTables. The 0009 migration's single
additive `execution_run_uid` column and Alembic version record were applied in
one transaction through the database container because no standalone catalog
URL is configured in this checkout. A readback confirmed version
`0009_execution_run_identity`, the column, and zero MetaTable rows. The clean
Alembic upgrade test also executed 0009 from scratch. This does not prove a
deployed release migration or recovery of a pre-existing active run.
