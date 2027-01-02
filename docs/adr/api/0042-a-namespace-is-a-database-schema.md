# ADR 0042: A namespace is a database schema

Status: Accepted (2027-01-01).

Implementation status: implemented in the API, the Python client, the migration runner, the
guides, the client skills and the Analyst's skills. Tested on SQLite, PostgreSQL 17, TimescaleDB,
MySQL 8.4 and SQL Server 2022; see [Verification](#verification). The Admin, in its own
repository, still has to read the one `namespace`.

Owner: MetaTables API, with client, Admin and Analyst consumers.

Supersedes [ADR 0028](0028-tables-in-several-namespaces.md). Amends
[ADR 0007](0007-database-enforced-table-access.md),
[ADR 0008](0008-mysql-mssql-table-workflows.md),
[ADR 0010](0010-import-external-tables-and-views.md),
[ADR 0013](0013-application-owned-migrations.md),
[ADR 0024](0024-namespace-and-table-access-roles.md),
[ADR 0025](../client/0025-application-encrypted-columns.md) and the table names of
[ADR 0041](0041-a-project-declares-its-concepts-in-code.md).

**Out of scope:** how the tables of existing applications move. This record describes the
result, as a new database has it.

## Context

People who know databases expect a namespace to be a schema. In MetaTables it is an access
group that only the catalog knows. Every managed table is in `public`, and its application is
written into its name: `public.ledger__account`.

- **We imitate schemas.** In the hosted catalog examined on 2027-01-01, 91 tables in 3
  namespaces are all in `public`, and each namespace has exactly one table prefix.
- **Another schema is not possible.** The hosted runtime refuses a default schema other than
  `public`, and `mt_owner`, which owns the tables, may create only there.
- **Applications are not separated.** A migration that generated drops for every table of the
  database reached every application's tables
  ([#125](https://github.com/MainSequenceCorp/MetaTables/issues/125)).
- **A table in several namespaces is hardly used.** None of those 91 tables is in two. One
  project declares it, for three tables that can each live in the second namespace alone.

## Decision

### 1. The model

**On a hosted engine a namespace is a real container in the database, and a table is in exactly
one.** The container has the namespace's name.

| | Today | After |
| --- | --- | --- |
| Declared in code | `__metatable_namespace__ = "ledger"` | the same |
| Table name in code | `__tablename__ = "ledger__account"` | `__tablename__ = "account"` |
| In hosted SQL | `SELECT … FROM ledger__account` | `SELECT … FROM ledger.account` |

`__metatable_namespaces__`, `add_to_namespace()`, `remove_from_namespace()` and the
membership table are removed. To share part of an application's tables, put them in a
namespace of their own, or grant a role on each table.

### 2. Each engine

| Engine | A namespace is | `ledger.account` is stored as | A table without a namespace is in |
| --- | --- | --- | --- |
| PostgreSQL, TimescaleDB | a schema | `ledger.account` | `public` |
| SQL Server | a schema | `ledger.account` | `dbo` |
| MySQL | a database | `ledger.account` | the runtime database |
| SQLite | only part of the table's name | `ledger__account` | the same file |

Models and revisions are the same on every engine.

Index and constraint names contain the namespace on every engine, as in
`ix__ledger__account__code`. In SQLite an index name is unique in the whole file, and a revision
must be able to use one name everywhere.

### 3. Names

A namespace name has lowercase letters, digits and underscores, does not start with a digit
and has at most 63 characters. It does not contain two underscores together or end with one, so
that `ledger__account` can be read in only one way. Names that an engine or MetaTables uses itself are
reserved on every engine, so that a namespace that works locally also works when hosted:

- `public`, `dbo`, `metatables`, `auto_ontology` (since 2027-01-02, [ADR 0038](0038-auto-ontology-deployed-with-the-api.md)),
  `information_schema`, `sys`, `guest`, `mysql`, `performance_schema`, `main` and `temp`;
- names that start with `pg_`, `db_`, `sqlite_`, `timescaledb_` or `_timescaledb_`.

The client and the API clean a declared name the same way: `erp-base` is read as `erp_base`. A
name whose cleaned form another namespace already has is refused. Of 20 names found in the
catalog and one large project, 19 change and none collide. Code that compares a namespace's
name with its own text must use the cleaned name.

### 4. Creation

Nothing changes for the person or the migration Job that creates a namespace: the first
registration, or `POST /namespaces/`, creates it, and the roles and the owning branch follow
[ADR 0024](0024-namespace-and-table-access-roles.md) and
[ADR 0029](0029-roles-for-a-branchs-workloads.md). On a hosted engine the API creates the
container with it. A registration comes before its migration's DDL, so the container is there
when the tables are created.

- **PostgreSQL, TimescaleDB and SQL Server:** in the same transaction as the catalog's row, so
  a failure leaves neither. On PostgreSQL `mt_owner` gets `USAGE` and `CREATE` on the schema.
- **MySQL:** `CREATE DATABASE` commits by itself. The catalog first records that the namespace
  is being created, and a retry completes it.
- **SQLite:** there is nothing to create. The catalog records the namespace, as today.

A container that exists and that MetaTables did not create is refused. Another application may
own it.

### 5. Access

Roles keep their meaning. Each namespace keeps its reader and writer database roles, granted
table by table: access to a container does not give access to its tables, and version tables and
reserved tables must stay without write privileges. On SQLite the roles, the grants and their
checks work as they do today.

Hosted caller sessions keep their default schema, and SQL names the namespace, always. Names
such as `asset` exist in two namespaces today, so a search through all of them would make a
short name depend on the order.

### 6. Migrations

A provider's version table is in its namespace: `ledger.alembic_version`, and
`ledger__alembic_version` on SQLite. Revisions name the schema of every table. Autogenerate
compares only the provider's own namespaces, so it cannot propose a change to another
application's tables.

### 7. Encrypted columns

An encrypted value is bound to its table and column
([ADR 0025](../client/0025-application-encrypted-columns.md)). Without prefixes two
namespaces can each have `account.token`, so the binding includes the namespace:
`ledger.account.token`, on SQLite too.

### 8. External tables

Their namespace is the container they are in. MetaTables never creates or changes it. Every
PostgreSQL database has a `public`, so a namespace's name is unique in its DataSource, no longer
in the whole catalog. `external-<source>` goes away. On MySQL, external tables are in the database
that the DataSource names and in no other: the login can grant access to every database on the
server, so any other name would open another application's tables, or the server's own.

## SQLite

SQLite is where applications are developed and tested, so it must accept what the hosted engines
accept. Everything stays in the one local file, as today: joins, transactions and foreign keys
work between any number of namespaces.

- **The name keeps the namespace.** Without it, tables of two namespaces would be the same table.
  One project has 117 tables in 17 namespaces; `audit_event` is in 11 of them, and 5 more names
  are in two.
- **The client does the translation.** When it compiles a statement or a revision for SQLite it
  writes `ledger__account`, and when it reads the database for autogenerate it turns the name back
  into `ledger.account`. SQLAlchemy's own schema translation is not enough: it drops foreign keys
  between namespaces, and Alembic's table rebuild does not follow it.
- **Hand-written SQL is not translated.** `ledger.account` in a text is unknown to SQLite, and the
  API does not rewrite SQL ([ADR 0007](0007-database-enforced-table-access.md)). The client gives
  the name to put in the text, `Account.sql_name()`: `ledger.account` when hosted and
  `ledger__account` locally. SQL that writes the name itself runs on one of them only.

## MySQL

- **One Environment for each server.** Databases belong to the whole server, so two
  Environments on one server would both need `ledger`. The second is refused, because the
  database exists and is not its own. PostgreSQL and SQL Server keep schemas inside each
  Environment's database and have no such limit.
- **The login needs more.** It must create databases and grant privileges on them, not only in
  the runtime database.
- The adapter refused every schema except the selected database, and some of its catalog queries
  read only that database. Both change for the databases of namespaces.

## Not decided here

**A migration login for each application.** Every migration uses the runtime login, which can
change every application's tables and the catalog. Namespaces as schemas do not change that.
They make it practical to give each application a role that may create only in its own schema.
Foreign keys between namespaces would then need `REFERENCES` on the other table.

## Implementation

What the code adds to the decision above:

- **One name for a table in every request.** The client names `ledger` and `account` on every
  engine, and the API decides how the table is stored. On SQLite it stores `public` and
  `ledger__account`, and returns that. Every table document says which engine its DataSource is, so
  the client can read the name back. A lookup by `namespace` and `physical_table_name` finds the
  table on SQLite by either name.
- **SQLite in the client** is a SQLAlchemy dialect of its own, `sqlite+metatables`. The names are
  put together when a statement is compiled and taken apart when a database is read. A migration
  on a caller's own plain `sqlite://` connection is refused, because it would create tables
  without their namespace.
- **The catalog records what stands behind a namespace**: a schema MetaTables created, one it did
  not, one being created (MySQL), or none (SQLite). The API creates tables only in the first.
- **A namespace's DataSource** is part of its identity, so two sources can each have a `public`.
- **Creating a database on MySQL commits**, so a request creates its namespaces before it changes
  anything else. An interrupted creation is completed by repeating the request, unless the
  database has tables by then: someone else made it. A view there may use the tables of another namespace, and of no other database.
- **The login is checked before any setup**: `CREATE` on the database on PostgreSQL, `CREATE SCHEMA`
  on SQL Server, `CREATE` and `GRANT OPTION` on every database on MySQL. An installation that
  exists already is told when its first namespace is created.
- **SQL Server ignores case and trailing blanks in names**, so an external schema `LEDGER` is not a
  namespace beside `ledger`. It is refused.
- **Existing catalogs.** System migration `0024_namespace_schemas` gives every table its one
  namespace and cleans the names. It changes nothing and says what to do when a table is in
  several namespaces, or when two names become the same. The previous release still runs then, to
  make that change. It moves no table. Until a namespace's
  older tables are moved into its schema, the API refuses to create that schema, and the
  application's migration stops before any DDL. Otherwise the application would get new, empty
  tables next to its old ones.
- **Encrypted values of older tables** are bound to the table's old name, such as
  `ledger__account.token`. Under the new name they do not decrypt, on any engine and also on SQLite,
  where the table itself stays. They have to be read under the old name and written again when an
  application is moved.
- **Table rebuilds on SQLite.** Alembic gives every copied foreign key the rebuilt table's own
  schema. MetaTables keeps each key on its own target.
- **External tables on SQLite** have no namespace, unless their name already begins with it.
- **Another namespace for a table** is written as a revision that creates the new table and copies
  the rows, and a later one that drops the old table. To the catalog the new one is another table.
- **A model that brings its own `__table__`** has to name the schema there. Otherwise the table would
  be created in the default schema and registered in its namespace's.
- **Removed:** `__metatable_namespaces__`, `add_to_namespace()`, `remove_from_namespace()`, the
  `namespace` option of an import, `schema_table_name()` with its helpers, and the scaffold's
  `--alembic-version-schema`.

## Consequences

- A namespace means what people expect, and database tools show one schema per application.
- Models, statements and revisions are the same locally and hosted. Hand-written SQL takes its table
  names from the client.
- One application can be listed, exported or given its own privileges without matching name
  prefixes.
- Names are shorter: the namespace no longer takes part of a table name's 63 characters.
- **Lost:** groups of tables that overlap and also cover tables added later.
- Putting a table in another namespace changes its name in SQL, so it is a migration.
- Local database tools show `ledger__account`, not a schema.
- The API returns one `namespace` again instead of `namespaces`. The client, the API and the
  Admin are upgraded together, as for ADR 0028.

## Alternatives

- **An attached file for each namespace on SQLite.** `ledger.account` would be real SQL there.
  But SQLite attaches at most 10 files to a connection in the builds that Python uses, has no
  foreign keys between files, and can leave a transaction in only some of the files after a
  crash. An application that is correct when hosted could not be tested locally. Rejected.
- **No namespace at all in SQLite's table names.** Tables of different namespaces with the same
  name could not exist together. Rejected.
- **`ledger__account` in the one database on MySQL too.** Several Environments could share a
  server. But a namespace would be something that only MetaTables knows, on a hosted engine.
  Rejected.

## Verification

**MetaTables' own tests** pass on SQLite, except three that failed before this change for other
reasons. They cover creating a namespace and the refusals, the same table name in two
namespaces, foreign keys between namespaces, migrations from the first revision, renames,
autogenerate, roles and refused SQL, encrypted values, imports, and the upgrade of a populated
catalog.

**On each database server**, on 2027-01-01, `tests/database_backend` passes except in
`test_time_index_write_failures.py`: three cases on MySQL and one on SQL Server fail in the same
way without this change. `test_namespaces.py` connects with the privileges that
[DataSources](../../api/data-sources.md#database-privileges-and-sql-behavior) asks for, not as the
administrator, and covers:

- creating a namespace, a schema that exists already, and a failure on the way: nothing is left,
  and on MySQL the next request completes it;
- a migration from the first revision, a later one that changes one of two tables with the same
  name, its downgrade, and autogenerate, which then finds no difference;
- access to one of two namespaces that have a table of the same name, and the refusal of reads,
  joins, subqueries and writes in the other;
- a foreign key between namespaces, for a person who cannot read the table it references;
- an encrypted value, which does not decrypt in the table of the same name;
- on TimescaleDB, a hypertable with compression and retention policies.

The tests that need PostgreSQL alone pass too.

**Before that, a prototype**, on 2027-01-01 with SQLite 3.53.1, SQLAlchemy 2.1.1 and Alembic,
outside MetaTables. It used one file and the models and revisions of a hosted engine, unchanged:

- tables named `order` in two namespaces; a join of three namespaces; aliases, subqueries, a
  CTE, an upsert, updates and deletes; a text value `ledger.account`, which stays as it is;
- a foreign key between namespaces, which refuses a row that references nothing;
- a revision that creates, changes and renames a table and an index, and a batch rebuild;
- autogenerate, which finds no difference after the tables are created, and writes
  `schema='sales'` for a new column.

The limits of attached files were tried in the same way; the behavior after a crash is from
[SQLite's documentation](https://www.sqlite.org/lang_attach.html). The counts come from the
hosted catalog and the source code of one project.
