# Register an existing table

External registration binds a relation that another owner already manages. It
verifies the physical relation and stores catalog metadata without creating the
relation or taking over schema evolution.

[The external-table example](../examples/external_table.py) describes
`public.external_positions` with SQLAlchemy and exposes a `register(...)`
function. Discover the appropriate source through the SDK, then pass its UID:

```python
from metatables import DataSource
from examples.external_table import register

source = DataSource.get_by_uid("your-data-source-uuid")
table = register(source.uid)
```

The relation must already exist, the runtime must be granted source access, and
the caller must satisfy catalog authorization. Choose a stable physical name,
explicit namespace, useful description, and an identifier unique within the effective API scope.

The result uses `management_mode="external_registered"`,
`schema_management_mode="external_registered"`, and active provisioning. The
DataSource's storage access mode is checked before physical work, which uses
the selected engine's registration and introspection implementation. A Python contract passing validation does not establish that the physical
relation matches it.

Ordinary deletion removes the external catalog registration; it does not drop the
external physical relation. Catalog references and protection can still block
unregistration. Schema changes must be coordinated with the external owner,
then reflected into the catalog through the supported introspection/registration
workflow. Keep any associated foreign-key models together so physical references
can be resolved consistently.
