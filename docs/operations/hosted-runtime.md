# Operate a hosted API

A hosted API's runtime database is declared by its deployment, not selected in
Settings. The API's `configuration.yaml` names the engine, the Environment Secret
holding the connection URI, and the public schema and TLS settings. Before every
rollout, the deployment workflow's migration Job prepares that database from the
new image, and a failure stops the rollout. API pods only open it. See
[ADR 0001](../adr/api/0001-unified-api-storage-and-local-sqlite.md) and
[ADR 0014](../adr/api/0014-main-sequence-release-jobs-and-production-migrations.md).

The repository's `.mainsequence/workflows/metatables-api.yaml` declares the
automatic FastAPI deployment at `api/metatables/main.py`, and the MetaTables Analyst
Harness Agent at `api/metatables_analyst/main.py`
([ADR 0019](../adr/agent/0019-metatables-analyst-agent.md)), which deploys after the API. It also declares
[Auto Ontology](#search-with-auto-ontology), which answers searches, at `api/auto_ontology/main.py`.
The API's file imports `metatables.api.metatables.main:app`; the server and its deployment-specific
`configuration.yaml` are installed under `metatables.api`. That configuration
disables local controls and declares the runtime database. The workflow uses no
release or branch UIDs. Apply it through the platform's repository workflow lifecycle;
installing or debugging the Python client does not deploy the API.

The FastAPI target requests 1 CPU and 2 GiB per pod. Each Environment owns its
release's `min_scale`. The shared workflow omits this field so redeployment preserves
the configured minimum. Development and production both use zero. A newly
created release also defaults to zero.

The next successful deployment applies a changed minimum. Verify it on the active
revision as well as the release. A minimum of zero permits the last pod to stop
after a quiet period. Periodic data calls and synthetic checks can keep it warm.
See [pods and connections](#size-pods-and-database-connections).

The Python package bundles this same workflow for [client discovery](../client/installation-and-connection.md).
Workflow API `3.0.0` derives a FastAPI release name from the directory containing
`source_path`, so the declared directory is also the client's exact lookup name.
Do not maintain a separate name constant in consuming projects. After changing
that source path, publish/install a matching package build. Clients select the
release in their SDK-owned Organization Environment, including when the API and
the consuming application belong to different repositories. Identical names in
other Environments are expected. Each Environment must have one matching visible
deployment; resolve duplicates within it. Hosted clients leave
`METATABLES_API_URL` unset; that variable accepts only loopback development URLs.

Serve `metatables.api.app.main:app` with hosted execution and one runtime DataSource. Start one
worker per runtime instance, configure the ordinary SDK session and the platform's
caller-assertion trust configuration (`MAINSEQUENCE_CALLER_AUTH_MODE=assertion`,
`MAINSEQUENCE_CALLER_ASSERTION_ISSUER`, `MAINSEQUENCE_CALLER_ASSERTION_JWKS_URL`,
`APP_NAME` and `MAINSEQUENCE_ORGANIZATION_ENVIRONMENT_UID`), and set
`local_mode_available: false` in `configuration.yaml` on shared deployments.

```bash
uvicorn metatables.api.app.main:app --host 0.0.0.0 --port 18473
```

The ingress must provide signed caller assertions. Unsigned User UIDs and the
runtime's own workload token cannot identify the human requesting a table
operation. The SDK verifies caller proof; MetaTables applies local resource policy.

The app installs the SDK request identity when it is created, and the platform's
FastAPI launcher checks that declaration before it serves a revision
([ADR 0017](../adr/api/0017-hosted-request-identity.md)). Releases before 0.1.21 do
not install it, so the launcher refuses their new hosted revisions. Without the
trust configuration the app installs nothing and admits no caller; an incomplete
configuration stops startup.

## Declare the runtime database

The deployment configuration is `src/metatables/api/metatables/configuration.yaml`,
packaged as `metatables/api/metatables/configuration.yaml`. It holds Secret names
and public settings, never secret values:

```yaml
local_mode_available: false
runtime_database:
  engine: timescale_db                      # postgresql | timescale_db | mysql | mssql
  uri_secret: METATABLES_RUNTIME_DATABASE   # Environment Secret holding the connection URI
  default_schema: public                    # optional; the engine default when omitted
  tls:
    mode: require                           # disable | require | verify-ca | verify-full
    ca_secret: null                         # optional Environment Secret names
    client_certificate_secret: null
    client_key_secret: null                 # set together with the certificate
serving:
  concurrency: 20                           # T; see "Size pods and database connections"
```

The Secret named by `uri_secret` holds a URI such as
`postgresql://metatables:password@host:5432/database`. The login is always
`metatables`; the Job and the API refuse any other. Use `postgresql://` or
`postgres://` for `postgresql` and `timescale_db`, `mysql://` for MySQL and
`mssql://` for SQL Server, and percent-encode special characters in the password.
Host, port, database, login and password come only from the URI. It takes no
query options: TLS and the schema come from `configuration.yaml`.

The certificate Secrets apply to PostgreSQL, TimescaleDB and MySQL. SQL Server
rejects them and maps `tls.mode` to its driver: `disable` turns encryption off,
`require` encrypts and trusts the server certificate without validating it, and
`verify-ca` or `verify-full` encrypt and validate it.

## Set up a hosted runtime database

Every Environment's runtime database is opened by the same login, `metatables`.
Database roles are server-wide, so each database server has one `metatables`
login, shared by every Environment's database on it. Its role names are the
same everywhere: the login and `mt_owner`, which setup creates. The database,
the login and its privileges are the database administrator's responsibility.
[DataSource database privileges](../api/data-sources.md#database-privileges-and-sql-behavior)
lists what MetaTables requires.

1. Once per database server, create the login. On PostgreSQL and TimescaleDB:

   ```sql
   CREATE ROLE metatables LOGIN CREATEROLE PASSWORD '...';
   ```

2. For each Environment's database, let the login create schemas: `metatables`, and one for
   each namespace:

   ```sql
   GRANT CREATE ON DATABASE production TO metatables;
   ```

   It also needs `CREATE` on the default schema.
3. Create the Environment Secret named by `uri_secret` in that Environment, holding
   `postgresql://metatables:password@host:5432/<database>`.
4. Set `runtime_database` in the API's `configuration.yaml`: engine, Secret name,
   schema and TLS.
5. Deploy the API. The migration Job initializes the database before the API rolls out.
6. Open **Settings** and check the declaration, the resolved connection, the
   `ready` status and the applied migration revisions.

The login and the catalog schema are both named `metatables`, so the login's default
search path (`"$user", public`) starts in the catalog. Application migration connections
are therefore pinned to `public`, and a provider with tables in `metatables` is refused
with `provider_tables_misplaced`
([MetaTables #50](https://github.com/MainSequenceCorp/MetaTables/issues/50)). Tables
created before 2026-09-30 may still belong to a retired `ms_ds_*_migration_owner` role. When
a migration reports `provider_tables_owner_unreachable`, a database administrator runs
`REASSIGN OWNED BY <role> TO mt_owner;` in that database. Granting the login that role
doesn't fix it.

## Deployment gate

In `.mainsequence/workflows/metatables-api.yaml`, the `migrate-system` Job
(`jobs/migrate_system.py`, exactly `metatables runtime upgrade`) runs from the
candidate image before the API rolls out, on every deployment. It reads
`configuration.yaml` and the Secret itself; it does not call the running API.
The Job and the API run as their own workload Users, so each declares
`access.secrets` view on the `uri_secret` Secret, and on any TLS Secret you set;
the platform grants it on push. It:

1. checks that the login can secure the database, on PostgreSQL `CREATEROLE` and `CREATE` on the
   database and on the default schema;
2. applies the system migrations;
3. registers the runtime DataSource, or updates its connection if the declaration changed;
4. gives each namespace without an owner the one code repository branch whose workloads
   registered its tables, read from the platform by UID as the Job; a namespace that
   does not resolve to one branch is left as it is
   ([ADR 0029](../adr/api/0029-roles-for-a-branchs-workloads.md));
5. sets up database access as far as the new release needs: the owner role, login
   passwords again after a rotation (per-User role passwords derive from the login
   password), and pending changes. It runs the full security check only on first setup
   or after system migrations; the daily security check covers the rest.

Any failure blocks the rollout. The Job prints `status` (`initialized`, `upgraded`
or `up_to_date`), `previous_revisions`, `revisions`, `data_source_uid` and
`namespace_owners`: how many namespaces are owned, those it resolved, and each one left
unowned with its reason (`several_branches`, `workloads_without_branch`, `no_workload`
or `platform_read_failed`). A new
runtime DataSource is recorded as created by the Job's SDK user.

A failed run names its cause. The error line gives the exception type, plus the
database server's SQLSTATE and message when the server answered. The
`metatables.bootstrap` logger writes the full error with its traceback to the Job
log, with passwords, tokens and connection-string credentials redacted. Settings
and API errors never carry driver text, which can include hosts and connection strings.

## Daily security check

The `check-security` Job (`jobs/check_security.py`, exactly
`metatables runtime check-security`) runs daily at 03:00 UTC
([ADR 0023](../adr/api/0023-daily-security-check.md)). It reads `configuration.yaml`
and the Secret like the migration Job, waits for a running migration, and skips while
the database still awaits its image's system migrations. It compares everything
MetaTables secures with the catalog's grants, repairs what differs, and records the
outcome, which the Admin's Database permissions panel shows. Its record also lists the
namespaces that still have no owning branch, under `namespace_owners`, read the same way
as the deployment without recording anything. Caller SQL keeps running.
A failed check fails the Job run, changes nothing, and is recorded with its error code.

The check also asks the platform about every stored caller. It forgets those whose User is
inactive, such as a deleted Job's, and drops the database roles they leave. The record
lists them under `callers` and `retired_roles`
([ADR 0023](../adr/api/0023-daily-security-check.md#deleted-callers-and-unused-roles)).

Run it from the Admin with **Run security check now**:

- after deploying a release whose notes list access rule changes;
- after changing grants, owners or roles directly in the database.

The API starts the Job (its workload has `edit` on `check-security`); a second request
while a run is pending or running is refused.

## API pods and Settings

API pods read the same declaration and Secret at startup and never run DDL. They
write no pointer to the pod's filesystem, so restarts and additional pods agree.
If the database is not migrated or registered, they report `migration_required` or
`registration_required` and serve no application operations until a deployment's
Job has run and the API has rolled out.

A Secret change takes effect on the next deployment. Pointing the Secret at a
different database follows the same procedure. Each database keeps its own
catalog, including registered tables and grants; nothing is transferred.

Settings is read-only in Hosted mode. It shows the declaration, the resolved
connection, the status and the migration revisions. `POST /runtime-bootstrap/configure/`,
`/migrate/` and `/activate/` answer 409: "The deployment manages the hosted runtime
database. Change runtime_database in the API's configuration.yaml or its Environment
Secret, then deploy the API." `metatables runtime initialize` uses `/migrate/`, so
it is Local only.

`GET /runtime-context/` reports the `bootstrap` descriptor without querying catalog
memberships. Pending bootstrap returns HTTP 200 with a null active DataSource, and
application routes remain unavailable. `managed_by` is `deployment` in Hosted and
`settings` in Local, and `can_configure` is false in Hosted. For admins,
`declaration` is the `runtime_database` section and `candidate` the resolved public
configuration, whose `password_secret_uid` is the URI Secret's UID.
`selected_source_uid` is the runtime DataSource UID once registered. Once active,
the descriptor supplies the source UID, dialect, parameter style and schema to
both clients.

Before the runtime is active, `/data-sources/` lists nothing and creating a
DataSource answers 409: registrations live only in the runtime catalog. The active
source cannot be replaced through `is_default` or redirected through a catalog
environment variable; change the declaration and deploy. The catalog and
application tables stay in that one database.

The verified hosted Environment remains display metadata supplied through ordinary SDK
interfaces. The declared database does not change SDK context or Environment requirements.

## Search with Auto Ontology

The same workflow deploys [Auto Ontology](https://github.com/NVIDIA/auto-ontology), which
answers the `/ontology/` routes and the Analyst's `deep_search`
([ADR 0038](../adr/api/0038-auto-ontology-deployed-with-the-api.md#amendment-2027-01-02-this-repository-deploys-it)).
It reads PostgreSQL and TimescaleDB only.

It needs no database and no Secret of its own. Its tables are in the runtime database, in the
schema `auto_ontology`. It connects as `mt_auto_ontology`, a login that can use that schema and
nothing else of the database. The deployment creates both; the login's password derives from the
runtime login's, as those of Users do. No namespace can be called `auto_ontology`, no caller's SQL
can read the schema, and the security check leaves it alone.

| Part | Name | What it does |
| --- | --- | --- |
| API | `auto-ontology`, release `auto_ontology` | Answers MetaTables' searches and questions. At most two pods; it sleeps when unused and wakes for a request. |
| Job | `upgrade-auto-ontology` | In each deployment, after `migrate-system`: creates or upgrades the schema and the login. |
| Job | `refresh-auto-ontology` | After each deployment and daily at 04:00 UTC: reads the shared tables' structure, then sends descriptions and concepts. |

All three read the Secret of the runtime database, `METATABLES_RUNTIME_DATABASE`, and follow its TLS
settings. After that Secret changes, the next deployment also gives the login its new password.

### Set it up

1. Deploy. After MetaTables' own migrations, the `upgrade-auto-ontology` Job prepares the schema,
   the `auto-ontology` API rolls out, and the `refresh-auto-ontology` Job fills it. The MetaTables
   API does not wait for them.
2. Share each namespace that search should cover with this repository's branch. Its owner runs:

   ```python
   ledger.grant_role(metatables_branch_uid, "data_viewer", principal_kind="branch")
   ```

   Tables of a project that names [concepts in its code](../client/define-and-migrate-tables.md)
   are sent without this.
3. Start the `refresh-auto-ontology` Job, or wait for its daily run at 04:00 UTC.
4. To answer questions as well as searches, choose an AI subscription: see below.

The Job prints what it did, for example
`{"status": "ok", "tables": 42, "columns": 310, "descriptions": 3, "projects": 2, "refused": 0}`:
the tables and columns it could read, the descriptions that differed, and the projects whose
concepts were sent. A refused project is logged with its reason and fails the run.

To check that it works, ask the API as someone who can see a shared table:
`GET /ontology/status/` answers `{"deployed": true}`, and `GET /ontology/search/?q=` with a word from
the table's name or description lists that table.

### Answer questions with an AI subscription

Turning a question into SQL needs an AI model. An admin chooses one in the MetaTables Admin,
under **Settings → AI for questions**: a subscription or key that is already signed in on the
platform (OpenAI, ChatGPT, Anthropic, OpenRouter or Meta), and one of its models. The platform
keeps the password or key; the database holds only which one was chosen.

- **Saving** lets Auto Ontology's own platform User use the subscription, and asks the model for one
  word. If that fails, the reason is shown, nothing is saved and the permission is taken back. It
  takes the subscription's owner or an Organization admin to save.
- **Who pays:** everyone's questions count against that subscription. A question takes several model
  calls. The platform runs a few calls of an Organization at a time; the others wait.
- **What is sent** to the AI provider: the question, and the names, types, keys and descriptions of
  tables and columns. No rows, and no query is run. That includes tables the person who asks cannot
  see; SQL that names one is withheld from them. The platform records each call.
- **Who can reach the sign-in:** whoever can change this repository's Auto Ontology could copy it, as
  with any credential shared with a workload. A copy works until it expires or is revoked at the
  provider.
- **Stop using it** ends the questions and takes the permission back. Searches go on.

| What you see | Why |
| --- | --- |
| `501 ontology_not_deployed` | The API has no `METATABLES_ONTOLOGY_RELEASE`: it was deployed from a workflow without Auto Ontology. |
| `502 ontology_unavailable` | Auto Ontology did not answer. The message names the cause. "no AI model": it was a question, and no subscription is chosen. "usage limit" or "sign in to it again": the chosen subscription needs attention. |
| `503 ontology_starting` | Auto Ontology was asleep and did not start in time. Ask again after the seconds in `Retry-After`. |
| Auto Ontology logs errors at each start: `REASONING_API_KEY is not set`, `No LLM available` | Expected. They are about keys of Auto Ontology's own, which are not used here: questions use the subscription chosen in the Admin. |
| Search finds nothing, `tables` is 0 | No namespace is shared with the branch yet. |
| `403` from Auto Ontology's own address | It lets in only this branch's APIs and Jobs. Search through MetaTables. |
| `upgrade-auto-ontology` fails: "must be PostgreSQL" | The runtime database is MySQL or SQL Server. Take Auto Ontology out of the workflow, as below. |
| `upgrade-auto-ontology` fails: "already holds other tables" | Something else made a schema `auto_ontology`. Rename it, then deploy again. |
| `upgrade-auto-ontology` fails: "has more rights than Auto Ontology may have" | Someone gave `mt_auto_ontology` an administrative right, such as `CREATEROLE`. Take it away. |

When `upgrade-auto-ontology` fails, the earlier Auto Ontology keeps running and the MetaTables API
deploys as usual.

### Back up, rebuild or remove it

A backup of the runtime database includes it. Nothing in it is an original except which AI
subscription was chosen: the tables' structure, descriptions and concepts come from MetaTables. To
rebuild it, run the SQL of step 3, deploy, and choose the subscription again.

To run without search:

1. Under **Settings → AI for questions**, choose **Stop using it**. That takes back Auto Ontology's
   permission to use the subscription, and works only while Auto Ontology is deployed.
2. In `.mainsequence/workflows/metatables-api.yaml`, delete the resources `auto-ontology`,
   `upgrade-auto-ontology` and `refresh-auto-ontology`, their steps `upgrade_ontology`,
   `deploy_ontology` and `refresh_ontology`, and, on the MetaTables API, the variable
   `METATABLES_ONTOLOGY_RELEASE` and the access to `auto-ontology`. Deploy. The `/ontology/` routes
   then answer `501 ontology_not_deployed`; everything else works as before.
3. Connected to the runtime database as `metatables`, with that database's name for `runtime`:

   ```sql
   DROP SCHEMA auto_ontology CASCADE;
   REVOKE CONNECT ON DATABASE runtime FROM mt_auto_ontology;
   DROP ROLE mt_auto_ontology;
   ```

## Size pods and database connections

One number, `serving.concurrency` in the API's `configuration.yaml` (T, default 20),
sizes each pod ([ADR 0022](../adr/api/0022-concurrent-requests-and-connection-reuse.md)):

- Route handlers run on T threads per process; further requests wait for a thread.
  MCP tool calls run on their own threads, and the route calls they make take route
  threads like any request.
- The catalog pool holds at most T connections, with no overflow.
- Caller sessions and table operations hold at most T connections per database server,
  idle or in use. A connection is reused only by the login that opened it, with the
  same password; each use sets its own timeout, read-only or write mode and search
  path, and PostgreSQL runs `DISCARD ALL` before the next use. A use that fails, is
  cancelled or leaves rows unread closes its connection. Idle connections close after
  60 seconds and every connection after 30 minutes, which bounds how long a session
  outlives a password change.
- When every connection to a server is busy, a request waits within its deadline,
  then answers 503 with `database_connections_busy` and `Retry-After: 1`. No statement
  ran, so retrying is safe.

On MySQL and SQL Server, a User's login-role connection closes after each use: neither
driver can reset a session, and SQL Server may keep a session's role memberships. It
still counts against T. The DataSource's own login is reused. Connection probes,
relation discovery and relation reads connect per call, outside T.

Keep maximum pods × 3T within the database's `max_connections`, minus a reserve for the
migration Job, the Admin and other clients. Per pod that counts T catalog connections, T
capped connections, and about T per-call connections, which the pod's T threads bound.
Each database server the API connects to has its own budget. At 10 pods and T = 20 that
is 600 connections. [Auto Ontology](#search-with-auto-ontology) uses the same server: count 40 more,
the limit set on its login. Raise T only when the budget allows it; changing it is a configuration
change and a deployment. The workflow requests 1 CPU per pod because one process uses
one core and 2 GiB for results in flight. After an idle period the first request
can wait for a pod to start. Hosted clients use [SDK readiness and caller
deadlines](../client/installation-and-connection.md#when-a-hosted-api-is-asleep).
Size for bursts using load tests against the development deployment.

### Read the signals before changing T

Each request's "HTTP request completed" log line carries, in its `data` field next to
`duration_ms`, where the API spent the time, in milliseconds. The platform's log API
returns `data` but no other field it does not know, so read them there:

| Field | Time spent |
| --- | --- |
| `thread_wait_ms` | From reaching the routes until the request's first step ran on one of the pod's T threads. Later steps of a request on a saturated pod can wait again; that time stays in `duration_ms`. |
| `admission_wait_ms` | Data requests only: waiting for one of the T data-request slots. |
| `connection_wait_ms` | Getting database connections: waiting for one under the cap, or opening one when none can be reused. |
| `db_ms` | Running statements and fetching their rows. |
| `db_statements` | How many statements those were. Each is at least one round trip, so `db_ms` divided by it approximates the latency to the database. |
| `commit_ms` | Waiting for transactions to commit, as the API saw it: at least one round trip each. Absent when the request committed nothing. |
| `catalog_lock_wait_ms` | Waiting for the catalog lock. Data requests and most run starts and ends share it; permission, schema and registration changes, such as a migration's `finalize-managed`, take it exclusively. Absent when the request never asked for it. |
| `catalog_lock_hold_ms` | How long the request kept the lock exclusively, until its transaction ended. Every other request that needs the lock waits meanwhile. Absent when it never held it exclusively. |
| `admission_ms` | Admitting the caller: the verified identity and the Team memberships its grants need. |
| `resolution_ms` | SQL routes and the runtime descriptor: resolving the DataSource and admitting the caller's database identity. |
| `execution_ms` | SQL routes: running the caller's statements, from getting the connection to the commit. |
| `serialization_ms` | SQL routes: rendering the JSON response. |

A time-index upload whose write the database failed answers 409 and adds why to `data`:

| Field | Meaning |
| --- | --- |
| `write_failed_step` | The step that failed: `prepare`, `lock`, `replace`, `insert` or `statistics`. |
| `write_failed_cause` | The cause, one of those the [client reports](../client/bounded-transfers.md#upload-and-recover). |
| `write_failed_database_code` | The SQLSTATE, or the database's own number or name for the error. `null` when it gave none. |

The phases do not overlap and include their own database time, which `db_ms` and
`commit_ms` also count; a route without SQL logs only `admission_ms`. The rest of
`duration_ms` is the API's other work, such as reading the body.

`commit_ms` and `db_ms` never count the same time, and commits are not in
`db_statements`. A SQL request usually commits twice, the caller's transaction and the
catalog's, even when it only reads, so a read's `commit_ms` is mostly latency to the
database. Both commits are in `execution_ms`; one that stores a new or changed caller is
in `resolution_ms`. Statements sent just before a commit, such as a permission refresh,
count as `db_ms`. A commit that fails counts in full.

Reusing a connection has two small costs without a field of their own. Checking that a
catalog connection is still alive is part of `connection_wait_ms`. On PostgreSQL and
TimescaleDB, checking a table operation's connection and resetting a session
(`DISCARD ALL`) are statements, in `db_ms` and `db_statements`. On MySQL and SQL Server
that work on the DataSource's own connections is only in `duration_ms`.

The two lock fields overlap the others, so never add them to a total.
`catalog_lock_wait_ms` is part of `db_ms`, and of `resolution_ms` on the SQL routes.
`catalog_lock_hold_ms` covers everything the request did while it held the lock. On
PostgreSQL and TimescaleDB the database measures the wait, without the round trip. On
MySQL and SQL Server the API measures it, one round trip included, so a few milliseconds
there can mean no wait at all. A wait that fails, for example at the lock timeout, counts
in full as the API saw it. The hold is always the API's measure. Local SQLite runtimes
report neither.

Once a minute each pod also logs a line such as
`database_connections total=42 max_connections=200 active=3 idle=27 unknown=12`: the
sessions open on the runtime database server, from every pod and client, by state.
Sessions of roles the `metatables` login cannot inspect count as `unknown`. The line
carries no role, user or query. Only PostgreSQL and TimescaleDB runtime databases are
counted; local runtimes log nothing.

| Signal | Limit | Action |
| --- | --- | --- |
| High thread or admission wait, low connection wait, CPU headroom | The pod's T threads | Raise T if maximum pods × 3T stays within `max_connections` minus the reserve; otherwise add pods. |
| High thread or admission wait with the pod's CPU near one core | The process | Add pods, not T. |
| High connection wait | The connection cap or connecting | The connection budget, not T. |
| High `catalog_lock_wait_ms` | Another request holds the catalog lock | Find the request with a high `catalog_lock_hold_ms` at that time, usually a migration's `finalize-managed`. If the waiting request takes the lock exclusively, it may instead be waiting for long data requests to finish. Neither T nor pods help. |
| `write_failed_step` is `lock` | Another transaction on the same table | On PostgreSQL and TimescaleDB an upload waits 5 seconds for the table's lock. Find the session that holds it in `pg_locks` and `pg_stat_activity`; the upload can then be sent again. |
| High `db_ms`, low `catalog_lock_wait_ms` | The database | Queries or database size; neither T nor pods help. |
| High `commit_ms` on writes, low on reads | The database finishing its commits | Its log storage, synchronous replicas or deferred constraints; neither T nor pods help. |
| High `db_ms` from many statements, each slow, or `commit_ms` high on reads too | Latency to the database | The network path between the pods and the database; neither T nor pods help. |
| `total` near `max_connections` | The database's connection limit | Neither T nor maximum pods can grow until the database allows more connections. |

## Application grants

Platform Users, Teams and their membership are resolved through the SDK. MetaTables
stores role bindings on tables and namespaces. Manage them through the Admin's
Access panels and the [access API](../security/ownership-and-sharing.md), and configure deletion
protection on individual tables. The [permission model](../concepts/permissions-namespaces-labels.md)
describes live inheritance and revocation.

## Source and physical operation readiness

The deployment registers the runtime DataSource. Once it is active, additional
[DataSources](../concepts/data-sources.md) are registered under **MetaTables → Data
Sources** through the regular registry API. The injected SDKCredentialStore saves
each entered password as a managed platform Secret and stores its UID; Hosted never
provisions a local key or applies MetaTables AES encryption to that Secret. The
runtime descriptor supplies authoring defaults from the runtime binding. Platform
Secret access retains its normal SDK Environment requirement.

DataSources are resolved from the application catalog. Platform Secret values are fetched
for each physical operation after resource authorization; it is not cached across
operations by MetaTables. TLS settings and keys are passed to the physical adapter,
with temporary files restricted to the operation's lifetime.

Test connectivity and table operations with a disposable source before admitting
production writes. Migration-role provisioning needs additional database privileges.
Read-only or disabled source modes must remain enforced even when a catalog actor
has edit rights. A catalog row staying visible after source revocation does not
mean a physical operation remains authorized.

Back up the runtime database as a unit. System migrations and application-provider migrations have independent histories. A root HTTP response is not proof those dependencies are
ready. Hosted platform integration must be verified in its actual environment;
isolated tests do not establish deployment readiness.

## Bounded transfer rollout

Apply catalog revision `0008_upload_receipts` before updating writers. Keep all traffic through Main Sequence; Artifacts and temporary URLs are not dependencies. Concurrent PostgreSQL/MySQL/SQL Server admission uses transaction-held shared catalog guards, while permission publication uses exclusive guards. Run the targeted engine matrix before production rollout: the current change has local SQLite and focused contract evidence, not hosted buffering/cancellation/RSS benchmarks. See [transfer compatibility](../client/bounded-transfers.md#retries-and-compatibility).
