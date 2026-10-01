# First API request

Start with an existing table you can view. Complete [installation and
connection](installation-and-connection.md), then run:

```bash
python -m metatables.examples.quickstart TABLE_UID
```

The [example](../examples/quickstart.py) retrieves the resource through
`MetaTable.get_by_uid(...)` and submits its contract to
`validate_existing_contract(table_contract=table.table_contract)`. It prints the
UID, optional identifier, and validation result. Contract validation does not
query application rows or alter the physical table.

From Python:

```python
from metatables import MetaTable

table = MetaTable.get_by_uid("your-table-uuid")
print(table.identifier, table.physical_schema, table.physical_table_name)
result = table.validate_existing_contract(table_contract=table.table_contract)
```

Use real UIDs from your catalog. Missing and invisible resources can both return
404. A storage-access failure is separate from a missing catalog grant: view
rights do not guarantee that the selected workload can reach the physical source.

Continue with [managed authoring](define-and-migrate-tables.md),
[external registration](register-existing-tables.md), or
[queries](query-and-mutate.md). The examples are application assets, not automatic
provisioning of a hosted account or a database.
