# Time-index table updates

An UpdateNode belongs to one time-index output table and inherits that table's
Organization and Environment UIDs. It has a public UID, update hash, optional
CodeRepositoryBranch UID, build configuration, and source-code reference. A
separate one-to-one UpdateDetails row stores current progress/status; UpdateRun
rows hold history. Update-to-update and update-to-table dependencies are
explicit edge tables. The new catalog does not use Django polymorphic models.

The internal [update repository](../../api/backend/persistence/updates.py)
currently creates a node with its details row and checks that dependency
endpoints exist in the same Organization Environment. Its sequential cycle
check prevents an edge that would make a directed cycle; repeat additions are
idempotent. A database uniqueness constraint prevents duplicate
`(update_hash, output_table_uid)` pairs. The repository also starts an
UpdateRun and sets details to updating (`U`), then completes that run as success
(`S`) or error (`E`) while recording its end time and last-update status.
A repeated completion with the same result returns the existing run; it cannot
change a completed result. A run cannot be completed under another update, and
a second run cannot start while the node's details remain active. The internal repository also
accepts only the existing writable UpdateDetails fields, records `last_update`
when omitted, and returns newest runs first with a 1–500 result bound.
The optional actor UID is stored as a reference, not used as an authorization
credential; calling use cases must enforce the current application permission
at execution time.

`POST /time-index-table-updates/get-or-create/` now connects the public
`TimeIndexTableUpdate.get_or_create()` method to that catalog. It requires the
authenticated actor's current edit grant on a registered time-index output
table. The pair `(update_hash, output_table_uid)` is the idempotency identity;
a repeat returns HTTP 200 and a new node returns HTTP 201. The request's
CodeRepositoryBranch UID is stored as an external reference, not used as proof
of table access. A focused client-to-ASGI test covers creation, repeat lookup,
and grant revocation. Source-code file storage and full update-detail/label
response hydration remain open before the complete mirror gate can pass.

`DELETE /time-index-table-updates/{uid}/dependencies/` now exposes the
clear-dependencies command to the public client. It requires the current local
edit grant on the update's output table and returns 404 for a missing or hidden
update. The command removes both update and table edges and clears
`ogm_dependencies_linked` and cached update priorities in one catalog
transaction. It returns the removed-edge counts; a second call returns zero
counts. No physical table content is changed. The focused client/API test
covers view-only denial, edit admission, response shape, and idempotency.

`POST /time-index-table-updates/{uid}/update-dependencies/` and
`POST /time-index-table-updates/{uid}/table-dependencies/` expose the two
public-client edge-creation methods. Both require a current edit grant on the
root update's output table and on the upstream update's output table or upstream
time-index table. Hidden or missing targets return 404. Duplicate edges are
idempotent, and an update cycle is rejected with 409. The internal repository
requires both endpoints in the same Organization Environment and serializes
cooperating graph writes through the Environment lock on PostgreSQL. The
focused client/API test covers both methods, target edit denial, duplicates,
cycle rejection, and subsequent removal of both edge kinds.

`PATCH /time-index-table-update-details/{update_uid}/` applies the mirrored
client's details patch. It requires the current edit grant on the update's
output table and returns 404 for a missing or hidden update. The accepted
fields are `active_update`, `update_pid`, `error_on_last_update`, `last_update`,
`update_statistics`, `active_update_status`, and `update_priority`; unknown
fields, null values for required state, and invalid status choices return 422.
When `last_update` is omitted, the catalog records the current UTC time. The
response has the public client's `TimeIndexTableUpdateDetails` fields. The
focused client/API test covers a successful patch, denied access, and malformed
input.

`POST /table-update-runs/` creates a historical run record for a visible
update when the caller holds an edit grant on its output table. It accepts the
update UID, optional start/end timestamps, error flag, and trace ID. The
response contains a new run UID, public update UID, timestamps, error flag,
trace ID, and the authenticated actor User UID. Creating this standalone run
record does not mark the update active or change UpdateDetails; the separate
start/finish execution workflow remains to be ported. The client/API test
checks the returned `TableUpdateRun` model and edit-grant denial.

`PATCH /time-index-table-updates/batch-set-end-of-execution/` accepts the
mirrored client's map from update hash to UpdateDetails field patches. It
rejects an empty map, unknown fields, missing or ambiguous hashes, or any
update whose output table lacks a local edit grant. Every requested update is
checked before any detail row is written, and all patches commit in one catalog
transaction. The result is an empty object, as expected by the public client.
The focused test proves that one inaccessible update prevents an otherwise
editable update from changing, then verifies a successful two-update patch.

`PATCH /time-index-table-updates/{uid}/set-start-of-execution/` starts one
active run and returns the `table_update_run`, current time-index catalog
statistics, index identity, and direct upstream update UIDs expected by the
public client's `set_start_of_execution()` method. It requires an edit grant
on the output table, rejects a second start while active with 409, and records
the current actor User UID. The focused client/API test verifies the returned
`TableUpdateRun`, active details state, denial, and duplicate-start outcome.
The catalog's `index_stats` value is the source of this response; the missing
physical-stat refresh/write path means full updater execution parity is still
open.

`PATCH /time-index-table-updates/{uid}/set-end-of-execution/` closes only the
run recorded as active for that update. It requires the output table edit grant,
rejects a historical or unrelated run, retains the execution-run link for
idempotent retries, and updates
the run and details in one catalog transaction. Repeating the same completed
result is idempotent; changing its error result is rejected. The public client
reaches this route in synchronous mode and receives the `metadata` and
`table_update_run` response keys. The nested `metadata` projection currently
contains only locally available table fields, so exact Django nested serializer
parity remains part of the wider response review.

`POST /time-index-table-updates/{uid}/set-last-update-index-time-from-update-stats/`
accepts the mirrored client's gzip and base64 statistics payload. It requires
the output table edit grant, caps decompression size, rejects unexpected keys,
and atomically merges global and nested coordinate progress plus column bounds
into the table's stored `index_stats`. Older progress cannot move the maximum
backward or the minimum forward. The public client hydrates the returned update
and can read the merged values through `TimeIndexMetaTable.get_data_updates()`.
The returned update currently uses a UID reference for `output_table`; exact
nested Django serializer parity remains part of the response review. The public client also reaches `GET /time-index-table-updates/{table_uid}/set-last-update-index-time/`, where the UID is the output TimeIndexMetaTable UID as passed by the existing method. The route requires the current edit grant, obtains current release-granted DataSource material, reads the physical global and per-coordinate maximum, rechecks catalog binding and grant under lock, and merges those maxima into `index_stats`. An empty physical table leaves stored stats unchanged. The physical query bounds coordinate cardinality at 10,000 and returns a safe error if exceeded; deployed PostgreSQL and TLS checks remain open.

The [constants endpoint](../api/update_constants.md) now projects the existing
update state codes from an API-independent module after signed caller proof.
It does not expose any update-node data.

The read-only `GET /time-index-table-updates/{uid}/get-all-dependencies-update-priority/`
action serves the public client's `get_all_dependencies_update_priority()` method.
It follows update-to-update edges and returns upstream nodes with the longest
path depth and inverse update priority. A caller needs a current local view grant
on the root output table. Each returned node must also have a view grant; a
hidden node cuts traversal through that node. A hidden or missing root returns
404. The response keeps `update_node_uid` and
`time_index_table_update_uid` for the public client's DataFrame contract, plus
the output table UID and physical name. Historic Django integer `id` and
`data_source_id` values do not exist in this catalog; `data_source_id` is null
and the stable `data_source_uid` is provided. This endpoint computes the
result per request rather than writing the Django dependency cache on GET.
The focused in-process client test covers visible and hidden edges and grant
revocation. High-volume graph timing and PostgreSQL behavior remain Stage 1
verification work.

**Concurrency limit:** PostgreSQL graph writes acquire a transaction-scoped
Environment advisory lock before the cycle check, so cooperating catalog
commands serialize graph changes. SQLite tests cannot prove that production
locking, and a concurrent PostgreSQL integration test remains required before
dependency mutation becomes an API operation. The CodeRepositoryBranch UID is
an external reference; Django does not authorize table access for this service.
Progress and logs projections remain incomplete. The run lifecycle here records
server-owned state only. Dependency
computation and actual updater execution remain in the SDK
during Stage 1.

Current schema is in [revision 0002](../../api/backend/migrations/versions/0002_updates_update_catalog_state.py).
Historical source: [Django update model](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/models/time_index_tables.py)
and [update-node base](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/models/base.py).

`POST /time-index-table-updates/get-table-updates-and-set-updates/` validates up to 500 update references and checks edit grants on every selected output table before changing any update details. It applies the shared detail patch and per-UID priorities in one catalog transaction, then returns update models, details, time-index profiles, and stored index statistics keyed by update UID. A denied update returns 404 without changing another selected update. The public-client test covers response hydration and this atomic denial.

## Chunked DataFrame uploads

The public `TimeIndexTableUpdate.post_data_frame_in_chunks` method posts gzip/base64 JSON records to `POST /time-index-table-updates/{update_uid}/insert-data-into-table/`. FastAPI checks the caller's local edit grant on the update's output table before decoding the payload or requesting the DataSource connection. Each physical transaction locks that relation, optionally removes overlapping time intervals for the uploaded index coordinates, inserts the rows, and rebuilds time-index minima and maxima from the physical table. The server ignores caller-provided `chunk_stats`. Successful uploads return HTTP 204.

A request accepts at most 8 MB compressed, 24 MB decompressed, and 10,000 records. Oversized chunks return HTTP 413 so the existing client splits and retries them. Physical and catalog commits remain separate: a catalog commit failure after physical insertion returns 503 and requires reconciliation. The focused public-client test and a disposable PostgreSQL overwrite test pass; deployed DataSource credentials, TLS, and outage recovery remain unverified.
