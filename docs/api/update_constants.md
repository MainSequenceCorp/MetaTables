# Time-index update constants API

`GET /time-index-table-update-constants` requires the signed caller assertion
and returns the existing TS Manager constants payload. The values live in the
API-independent `api.backend.domain.update_constants` module. The operation
does not access the catalog, User/Team directory, DataSources, or updater
state, so it can be exposed before object permission routes.

The payload preserves the state codes `S`, `E`, `Q`, `U`, `Q_L`, `ST`, and `I`,
their `ACTIVE_UPDATE_CHOICES` labels, and the legacy ancillary keys in the
Django response. The `Innactive` spelling and local Ray address are preserved
as response values for this Stage 1 parity checkpoint; they are not operational
configuration for the new service. A later contract change would need an
explicit client migration.

Missing or invalid caller proof returns 401; unavailable proof verification
returns 503. End-of-pass tests should compare the complete JSON object against
the Django baseline and inspect its OpenAPI operation.
