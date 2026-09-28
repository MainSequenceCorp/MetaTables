# MetaTables documentation

MetaTables combines a governed table catalog, a database API, and a Python client
for application data. Start with the concepts, then choose the client or API
journey that matches your role.

## Concepts

- [Architecture and glossary](concepts/architecture.md): the client, API, catalog, and physical storage.
- [Identity and scope](concepts/identity-and-scope.md): UIDs, identifiers, physical names, and namespaces.
- [Contracts and lifecycle](concepts/table-contracts-and-lifecycle.md): table representations, ownership, and provisioning.
- [Time-index tables and updates](concepts/time-index-tables-and-updates.md): observation coordinates, producers, dependencies, and statistics.
- [Permissions, namespaces, and labels](concepts/permissions-namespaces-labels.md): identity, grants, visibility, and propagation.

## Python client

- [Installation and connection](client/installation-and-connection.md)
- [First API request](client/quickstart.md)
- [Tutorial: recorded prices to a readable table](client/tutorial.md)
- [Define and migrate managed tables](client/define-and-migrate-tables.md)
- [Register existing tables](client/register-existing-tables.md)
- [Query and mutate](client/query-and-mutate.md)
- [Build an updater](client/build-an-updater.md)
- [Read existing time-index tables](client/read-existing-time-index-tables.md)
- [Local storage](client/local-storage.md)

## API and operations

- [API overview](api/overview.md) and [authentication and errors](api/authentication-and-errors.md)
- [Tables, queries, and migrations](api/tables-and-migrations.md)
- [Time-index data and updates](api/time-index-and-updates.md)
- [Generated HTTP reference](api/reference.md)
- [Configuration](operations/configuration.md), [local runtime](operations/local-runtime.md), and [hosted runtime](operations/hosted-runtime.md)
- [Catalog migrations](operations/catalog-migrations.md)
- [Recovery, deletion, and observability](operations/recovery-and-observability.md)

## Reference and contribution

- [Python exports](reference/python.md), [CLI](reference/cli.md), and [capabilities](reference/capabilities.md)
- [Architecture and dependency boundaries](contributing/architecture-and-boundaries.md)
- [Testing](contributing/testing.md) and [documentation maintenance](contributing/documentation.md)
- [Publishing and releases](contributing/releasing.md)
- [Executable examples](examples/README.md)

Architecture choices and breaking storage changes are recorded in [the ADR index](adr/index.md).
