# ADR 0037: A renamed table keeps its MetaTable

Status: Accepted (2026-12-20).

Implementation status: implemented on development (client migration runner, the
finalization route). Tested end to end on SQLite; PostgreSQL, MySQL and SQL Server not
yet run.

Owner: API, which owns catalog identity and finalization. The client recognizes the
rename.

Amends [ADR 0013](0013-application-owned-migrations.md), lifecycle steps 2 and 5.

## Context

A MetaTable's uid is the only identity a consumer can hold on to: clients, updaters,
the Analyst, foreign keys of other tables, and any catalog outside MetaTables that
mirrors it. The catalog finds a provider's table by its physical binding, data source
+ schema + table name, and nothing changed the name of an existing binding.

So a revision with `op.rename_table("a", "b")`, and a model whose `__tablename__` is
`b`, reserved `b` as a new MetaTable with a new uid. The MetaTable of `a` was no longer
declared and its table was gone, so finalization deleted it as a removed table, with
its roles, namespaces, labels, updates and runs; a table whose foreign key pointed at it
failed finalization instead
([MetaTables #192](https://github.com/mainsequence-projects/MetaTables/issues/192)).

## Decision

**A rename written in a revision keeps the MetaTable.** Only its physical binding moves.

1. **The client follows table names through the revisions the catalog has not seen.**
   Each MetaTable records the revision its binding was last finalized at. Before it
   reserves anything, an upgrade replays the provider's revisions offline, as
   `alembic upgrade --sql` runs them, and follows each table through the revisions
   after that one. `op.rename_table(old, new)` and `ALTER TABLE old RENAME TO new` in
   `op.execute` are renames. A model whose table name such a rename produces reuses the
   MetaTable of the old name instead of reserving one. A retry after a failed
   finalization replays the same revisions and finds the same rename.

2. **Finalization renames the binding, after looking.** The client sends the MetaTable
   in `renamed_meta_tables` with its old and its new name. The API renames it only when
   the row still has the old name, no other MetaTable has the new one, the new table
   exists and the old one does not. It changes `physical_table_name` and the contract's
   physical name, then reconciles the table as any other. Renamed tables are finalized
   right after the version table, so a table that references one resolves its new name
   in the same run. `tables.migrate`, which admits the rest of finalization, admits it:
   the binding is part of the managed contract. A reservation of the new name that was
   never finalized, which `revision --autogenerate` against a database makes when the
   model's identifier changed too, has nothing attached: the rename deletes it.

3. **Everything attached to the uid stays.** Roles, namespaces, labels, descriptions,
   the identifier, updates, runs, and other tables' foreign keys, which hold the uid.
   The finalization commit reconciles the table's database privileges under the new
   name, as for any changed table. PostgreSQL and SQL Server keep a relation's
   privileges across a rename; MySQL does not, and that reconciliation is what grants
   them again. Neither MySQL nor SQL Server has been run.

4. **A downgrade gives the old name back.** A downgrade that reverts a rename renames
   the MetaTable back instead of removing it, and the next upgrade renames it again.

5. **What cannot be told apart fails before any DDL**, names the tables and migrates
   nothing:

   - a rename to a name no model declares, whether a model still declares the old name
     or its model was removed: rename the model's table too, or drop the table. A removed
     model's MetaTable would otherwise be deleted as removed while its rows live on under
     the new name;
   - a rename to a name another MetaTable already has: an active or external table, or a
     reservation another provider made. Only this provider's own reservation gives way
     (step 2); finalization refuses any other, and by then the rename has run;
   - a rename and a new table with the old name in one run: the catalog cannot hold
     both names at reservation, so release the new table after the rename;
   - a revision the replay cannot follow (SQL it does not read, a revision that fails
     without a database, a schema move) while a table the models no longer declare is
     still alive, and a model declares a new table: it may be a rename or a drop and a
     create. Write the rename with `op.rename_table`, or drop the table with
     `op.drop_table` before that point.

   A model that keeps its `__metatable_identifier__` but whose new name no rename
   produces is refused at reservation, because the identifier is in use; before this,
   the unique index answered 503. `revision --autogenerate` meets that refusal after a
   rename, as it writes a drop and a create: a rename is written by hand. Any other run
   behaves as before.

## Not decided here

A **column rename** is not a table identity change. Column names, types and keys are
reconciled from the database at every finalization, and descriptions, labels and
encryption the model declares are sent again under the new name. What the catalog keeps
by column name and no model declares does not follow: column metadata set only through
the API or the Admin, and a time-index table's `time_index_name` and `index_names`,
which finalization sets only when it creates the time-index profile. That needs its own
decision and fix.

## Verification

`tests/e2e/test_table_rename.py` runs the public client against a disposable SQLite
API. A rename by `op.rename_table` and by SQL keeps the uid, namespace, labels,
description and every catalog row attached to the uid (grants, namespace memberships,
labels, the time-index profile, update nodes and runs); the search document and the SQL
policy follow the new name, and the referencing table resolves the same uid. A rename
with a new column in the same revision, a chain within one revision and across two the
catalog has not seen, a downgrade and a new upgrade, and a retry after a failed
finalization keep the uid; a rerun changes nothing. A drop and an unrelated create are
not taken for a rename. An unfollowed rename, a schema move, a rename the models do not
follow or declare, and a rename to a name an external table or another provider's
reservation holds fail before any DDL; a reservation the provider made while authoring
gives way to the rename, autogenerate refuses a renamed model that keeps its identifier,
and `PATCH` still refuses a managed contract that names its table.

PostgreSQL, TimescaleDB, MySQL and SQL Server have not been run. The tests take only the
SQLite runtime; each claim above that depends on the engine is unverified there:
PostgreSQL and SQL Server keeping privileges and foreign keys across a rename, a
TimescaleDB hypertable keeping its chunks and policies, and MySQL's grants being issued
again by the reconciliation, which revokes every privilege of its roles and grants the
current names.
