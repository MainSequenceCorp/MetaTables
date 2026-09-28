# Relational table contract normalization

`api.backend.contracts.table_contracts.normalize_table_contract` ports the
neutral `relational-table.v1` payload rules from Django TS Manager into the
API-independent Python package. Internal catalog registration now invokes it
when a contract is supplied and stores normalized column, index, and foreign-key
projections in the same transaction. No FastAPI data route calls registration yet.

## Ownership and shape

The application owns the normalized table contract. A contract contains a
`physical` schema and table name, at least one column, optional indexes, and
optional foreign keys. `physical.table_name` is an unqualified SQL identifier
for an external registration. A platform-managed registration omits that name
because the backend assigns it; finalization may pass the backend-owned name
explicitly. A schema may use a quoted database name, but its value cannot
contain a NUL byte. Column names may include spaces and Unicode characters to
represent reflected quoted PostgreSQL columns; only a NUL byte is rejected.

```python
from api.backend.contracts.table_contracts import normalize_table_contract

contract = normalize_table_contract(
    {
        "version": "relational-table.v1",
        "physical": {"schema": "analytics", "table_name": "asset"},
        "columns": [
            {"name": "uid", "data_type": "uuid", "primary_key": True},
            {"name": "Column 0", "data_type": "float64"},
        ],
        "indexes": [{"columns": ["Column 0"]}],
    },
    management_mode="external_registered",
)
```

The result supplies explicit defaults for column nullability, uniqueness,
ordinal position, labels, index uniqueness and method, and empty index and
foreign-key lists. Foreign keys retain their optional name, check that source
columns exist, require equally sized source and target column lists, and
normalize `on_delete` to `cascade`, `restrict`, `set null`, or `no action`.
For a platform-managed UUID primary key, a missing server default becomes
`gen_random_uuid()`; an external registration does not gain that default.

## Validation and effects

Invalid payloads raise `ContractValidationError` with stable `code` and
`field` properties. Examples include `unsupported_contract_version`,
`invalid_identifier`, `duplicate_column`, `unknown_index_column`,
`unknown_foreign_key_column`, and `invalid_backend_type`. The validator checks
that `backend_type` contains only the restricted PostgreSQL type characters;
it does not execute SQL. It does not check whether a DataSource exists, whether
a physical table or foreign-key target is visible, or whether the actor may
register a table. The internal catalog registration resolves foreign-key target
MetaTables within the same Organization and DataSource and checks that target
columns exist and form a primary key or unique set. Future use cases must
still check permissions, actual DataSource capabilities and physical existence
before committing a catalog row or performing DDL.

Normalization itself is pure. Registration's projection writes run inside the
caller's catalog transaction and fail before inserting the source table when a
foreign-key target is invalid. The focused tests in
`tests/contracts/test_table_contracts.py` and
`tests/catalog/test_contract_projection.py` cover the neutral rules and their
catalog materialization. Physical registration, contract replacement,
introspection, and DDL remain Stage 1 work.

The first [FastAPI projection](../api/contract_validation.md) exposes this pure
normalizer at `POST /meta-tables/validate-contract` after signed caller proof.
It has no catalog or physical side effect and does not use Django permission
facts. Validation of a saved table still requires an authorized table route.
