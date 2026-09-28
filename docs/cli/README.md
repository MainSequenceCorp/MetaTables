# MetaTables CLI

The independent package provides the `metatables` executable. It mirrors the MetaTables command groups previously exposed by the MainSequence CLI:

- `metatables serve --local`: run this package's standalone local service. `--migrate` applies catalog migrations first; `--port` selects the loopback API port. See the [local library runtime guide](../operations/local_runtime.md).
- `metatables meta-table`: list, detail, run_query, delete, can_view, can_edit, add-label, remove-label, and the eight user/team grant actions. The `meta_table`, `add_label`, and `remove_label` aliases remain.
- `metatables time-index-table`: list, detail, run_query, refresh-search-index, search, description-search, column-search, delete, can_view, can_edit, add-label, remove-label, and the eight grant actions.
- `metatables migrations`: scaffold, current, revision, upgrade, downgrade. These commands use this package's Alembic migration implementation.
- `metatables code-repository time-index-table-updates list`: the former branch-scoped update listing.

`--json` is a top-level option. List and search commands retain `--filter` and `--show-filters`. Existing MainSequence CLI login supplies the user session; this package does not implement a second platform login. Set `METATABLES_API_URL` to the independent service API root before making MetaTables HTTP calls. The table command transport sets only the MetaTables client models' API root, so it cannot silently call the old Django TS Manager endpoints.

## Current integration limit

The command names and client calls are ported. The FastAPI service currently exposes contract validation and update constants; table CRUD, search, sharing, branch-update listing, and migration lifecycle routes are still being built. The branch update command also needs a service-side branch UID filter and matching client filter contract. These commands cannot yet claim end-to-end behavior parity. The current SDK working branch also lacks `require_code_repository_metatables_data_source`, which prevents the extracted client module from importing until its SDK dependency and client use of that helper are reconciled.

See [HTTP operation map](../python_package/http_operation_map.md) for route progress and [client ownership ADR](../adr/0006-client-api-code-ownership.md) for the package boundary.
