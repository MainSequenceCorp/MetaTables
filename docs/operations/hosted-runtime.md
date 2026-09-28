# Operate a hosted API

Serve `api.app.main:app` with the hosted runtime profile and a configured PostgreSQL
catalog. The distribution includes the API package and catalog migrations.
Configure trusted platform ingress, the SDK's caller verifier and workload session,
and the runtime's source grants before enabling storage traffic.

```bash
export LOCAL_MODE=false
export METATABLES_RUNTIME_PROFILE=hosted
# Configure METATABLES_CATALOG_DATABASE_URL and the SDK using deployment secrets.
export METATABLES_DATA_SOURCE_UID=your-platform-data-source-uuid
uvicorn api.app.main:app --host 0.0.0.0 --port 8001
```

The ingress must provide signed caller assertions. Unsigned User UIDs and the
runtime's own workload token cannot identify the human requesting a table
operation. The SDK verifies caller proof; MetaTables applies local resource policy.

## Catalog admission is an operational prerequisite

Provision the Environment's Organization/protection policy and active Organization
and Team membership through a trusted server-side administration process using
`CatalogRepository` and `ActorMembershipRepository`. The service currently has no
public membership provisioning endpoint or automatic membership synchronization.
Missing Environment policy yields unavailable admission; an absent/inactive hosted
member is denied.

Table and namespace grants are also API-owned catalog facts. The internal
repositories implement them, but inherited client sharing actions are not public
administration endpoints. Keep provisioning inputs trusted and scoped. The
[permission model](../concepts/permissions-namespaces-labels.md) describes propagation
and revocation behavior.

## Source and physical operation readiness

Set `METATABLES_DATA_SOURCE_UID` to the effective platform source. The authenticated
runtime descriptor validates this source against the caller's Organization and
Environment through the SDK and supplies client authoring defaults.

Runtime DataSource access goes through SDK methods. Current material is fetched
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
