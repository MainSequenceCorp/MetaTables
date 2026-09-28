# Contract validation API

`POST /meta-tables/validate-contract` is an independent FastAPI
MetaTables operation. It requires the signed caller assertion, then calls the
API-independent `normalize_table_contract` function. It does not read catalog
records, DataSource credentials, User/Team membership, or object grants, and
has no physical effect. It validates only the caller's submitted payload.

Example request:

```json
{
  "management_mode": "external_registered",
  "table_contract": {
    "physical": {"schema": "analytics", "table_name": "asset"},
    "columns": [{"name": "uid", "data_type": "uuid", "primary_key": true}]
  }
}
```

A successful response contains `ok: true`, `contract_version`, and
`normalized_contract`. Invalid contracts return HTTP 422 with a `detail`
object containing `code`, `field`, and `message`. Pydantic request-shape errors
use FastAPI's standard 422 response. Missing or invalid caller proof returns
401; unavailable caller trust configuration or public-key discovery returns
503. The route is an independent MetaTables contract and does not promise
Django's `/api/v1/` path or DRF error envelope.

At the Stage 1 test gate, verify the signed-caller requirement, one valid
external and platform-managed contract, stable validation code and field, and
the generated OpenAPI operation. This endpoint performs no catalog mutation.

`POST /meta-tables/{table_uid}/validate-contract` resolves the actor's scope
and current MetaTables Team membership, then reads the table through
the view-grant predicate. It accepts the same contract payload as the public
client's `MetaTable.validate_existing_contract` method. A missing contract
falls back to the stored table contract. It returns `meta_table_uid` alongside
the normalized result. It never returns a table outside the asserted
Environment or the actor's local grants. Hosted admission requires catalog
Organization membership; local admission uses the authenticated SDK scope.
An explicitly inactive catalog member is denied in both modes. Membership denial is 403 and a missing
or hidden table is 404. The endpoint does not use a Django User/Team directory.

The separate [schema graph route](../metatables/schema_graph.md) uses the same
local actor boundary and view-grant predicate for every returned node and edge.
