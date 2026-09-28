# Operate a hosted API

Serve `api.app.main:app` with hosted execution and a configured PostgreSQL
catalog. The distribution includes the API package and catalog migrations.
Configure trusted platform ingress, the SDK caller verifier, and the API’s SDK
session for platform Secret access before enabling storage traffic.

```bash
export METATABLES_LOCAL_RUNTIME=false
# Configure METATABLES_CATALOG_DATABASE_URL and the SDK using deployment secrets.
# Optional: override the catalog default after registering a source.
# export METATABLES_DATA_SOURCE_UID=your-metatables-data-source-uuid
uvicorn api.app.main:app --host 0.0.0.0 --port 8001
```

Leaving `METATABLES_LOCAL_RUNTIME` unset also selects hosted execution. No separate
runtime profile setting is required.

The ingress must provide signed caller assertions. Unsigned User UIDs and the
runtime's own workload token cannot identify the human requesting a table
operation. The SDK verifies caller proof; MetaTables applies local resource policy.

## Application grants

Provision application Team membership through a trusted server-side
administration process using `ActorMembershipRepository`. Configure deletion
protection on individual tables. The service has no public Team membership provisioning
endpoint. Authenticated callers need no separate membership admission row.

Table and namespace grants are also API-owned catalog facts. The internal
repositories implement them, but inherited client sharing actions are not public
administration endpoints. Keep provisioning inputs trusted and scoped. The
[permission model](../concepts/permissions-namespaces-labels.md) describes propagation
and revocation behavior.

## Source and physical operation readiness

Register a [DataSource](../concepts/data-sources.md) through the API and mark it as
default, or set `METATABLES_DATA_SOURCE_UID` to a registered source UID. The runtime
descriptor supplies client authoring defaults. MetaTables owns the source
configuration, capabilities, and catalog grants; platform Secrets supply credential
values through the ordinary SDK resource API. Secret access requires a registered
repository branch with an Environment, as it does for other SDK Secret operations.

DataSources are resolved from the application catalog. Platform Secret values are fetched
for each physical operation after resource authorization; it is not cached across
operations by MetaTables. TLS settings and keys are passed to the physical adapter,
with temporary files restricted to the operation's lifetime.

Test connectivity and capabilities with a disposable source before admitting
production writes. Migration-role provisioning needs additional database privileges.
Read-only or disabled source modes must remain enforced even when a catalog actor
has edit rights. A catalog row staying visible after source revocation does not
mean a physical operation remains authorized.

The catalog and physical database need independent backups, migration procedures,
and failure handling. A root HTTP response is not proof those dependencies are
ready. Hosted platform integration must be verified in its actual environment;
isolated tests do not establish deployment readiness.
