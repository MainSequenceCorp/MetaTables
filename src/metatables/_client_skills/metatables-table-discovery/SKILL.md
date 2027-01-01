---
name: metatables-table-discovery
description: "Find existing MetaTables and time-index tables before reading data or authoring a new table: filter the catalog by namespace or label, search by column name, and confirm a candidate. Excludes building tables and writing their descriptions, labels and column metadata, which the table skill covers."
---

# Finding tables

How to write what people search for, such as a table's description, labels and column
metadata, is in the [table skill](../metatables-meta-tables/SKILL.md#build-a-table-every-attribute).

## Find a table

Look before writing code that reads data the user describes in words, and before
authoring a new table. Reusing a table beats creating a near-duplicate.

Send the lookup directly. Never use a search as a readiness probe. Follow
[hosted requests](../metatables-hosted-requests/SKILL.md) for cold starts and
deadlines. Surface a timeout separately from a successful search with no hits.

To find a table, filter the catalog. `filter_by_body` sends the filters as
JSON and returns visible table definitions. To read rows from a table you
already have, call `table.read_rows(...)` directly.

```python
from metatables import MetaTable

tables = MetaTable.filter_by_body(namespace="ledger")        # by namespace or label
hits = MetaTable.column_search("clean_price")                 # by column name
```

```bash
metatables meta-table column-search clean_price
metatables time-index-table column-search price --filter namespace=vendor
```

- `column_search` matches part of a column name. Try the words likely to appear in
  names: `price`, `yield`, `isin`.
- Read each candidate's `description` and columns to confirm the grain, the time
  index, the cadence and the units before using it.
- Results contain only tables you can read. When the data surely exists but nothing
  matches, ask the user for the owner or identifier. Do not create a duplicate table.

Search by description, business term or plain question exists only where the API is
deployed with Auto Ontology: ask the MetaTables Analyst, or use the Admin. Without it
the API answers `ontology_not_deployed`; say so instead of guessing.
