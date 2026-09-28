# Labels and search

The independent MetaTables application will own labels and search documents for
its own tables and updates. Its labels will refer to local object UIDs, not
Django content types or numeric Django object IDs. Search results, counts, and
facets must use the same application-owned permission predicate as ordinary
object lists; a match must not disclose an inaccessible object.

The current Django implementation combines the
[search-index model](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/models/search_index.py),
[refresh logic](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/search_index_refresh.py),
[Celery tasks](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/tasks.py),
and the shared Django labeling model. Those links are historical source evidence,
not dependencies for the new application.

The local label model and internal mutations are implemented. No search index,
embedding adapter, refresh job, or search API has been ported yet. Stage 1 must
define text/vector/trigram ranking, refresh after successful catalog changes,
idempotent retries, deletion cleanup, and behavior when embedding generation is
unavailable. Their exact API responses and tests will be documented here when
implemented. Search refresh is internal work; it does not act using a past
requester's permissions.

## Local label catalog checkpoint

[ADR 0005](../adr/0005-local-label-catalog.md) now owns Label UIDs,
Organization-scoped name/slug identity, and separate local MetaTable and
update-node links. Internal add, remove, and replace operations resolve active
labels by UID or normalized name and preserve unique links. Target deletion
cascades its links. No Django content type, integer object ID, or shared
labeling table is used. The repository does not admit HTTP operations;
callers must first apply local object and operation permissions. Search result
visibility and refresh are still open.
