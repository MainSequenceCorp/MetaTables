# MetaTable schema graph

`api.backend.persistence.schema_graph.SchemaGraphRepository` builds an internal
foreign-key graph from the independent catalog. The requesting actor's User,
Organization, Environment, and active Team facts must already be trusted.
The root table must pass the local view-grant predicate. Every traversed
source **and** target must pass that same predicate before an edge is returned.
Invisible tables cannot appear as nodes, edges, graph counts, or limit errors.

The graph follows outgoing foreign keys by default. `include_incoming=true`
also follows incoming keys. `depth` is 1–5, matching the Django graph action's
traversal range. The result has `root_uid`, `depth`, `include_incoming`, `nodes`,
and `edges`. Each node describes a MetaTable or time-index table; each edge
contains source/target UIDs and columns, constraint name, `on_delete`, and
`meta_table_to_meta_table` relationship type. Results are deterministic by UID.
The internal query caps visible graph size at 1,000 nodes and 2,000 edges.

This graph deliberately uses the catalog's stored `physical_schema` value.
An empty value means the DataSource default schema and is not resolved by a
Django call during graph traversal. It is a TS Manager schema graph, separate
from Pod Manager's infrastructure graph, which no longer includes MetaTables
under the agreed extraction.

`GET /meta-tables/{table_uid}/schema-graph` now exposes the internal graph to
the public `MetaTable.get_schema_graph` client method. The route uses the same
application-owned actor membership and object-grant predicate as the detail
validator. It clamps depth to 1–5, matching the historical Django action, and
returns 404 when the root is absent or invisible. The client-to-ASGI test
checks the route, response, and revocation. It also verifies that a hidden
incoming table and edge disappear, appear when a direct grant is added, and
disappear after revocation. The Stage 1 gate still needs a deployed
authentication check and fuller time-index and copied Namespace grant cases.
