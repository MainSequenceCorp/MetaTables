# Permissions, namespaces, and labels

See the dedicated [Security model](../security/index.md) for administration, the
[actions and roles](../security/permissions.md), the [access APIs](../security/ownership-and-sharing.md),
audit history, platform-fact freshness, and schema-execution limits.

Access is a role granted on a namespace or a table: `metadata_viewer`, `data_viewer`,
`data_writer`, `editor` or `owner`, each including the one before it. Tables combine
their direct bindings, their Teams' bindings and the bindings on their namespace; the
strongest role wins. The API filters lists, counts, search, and lineage
by the same roles; hidden resources generally return 404. Organization admins hold
every action, data included.

## Who holds a role

A role is held by one of three kinds of principal, and each kind is for one thing:

| Principal | Stands for | Used for |
| --- | --- | --- |
| User | one person | a person's own access |
| Team | a group of people, kept by people in the platform | people who share access |
| Branch | every Job, release and Agent declared on a code repository branch in this Environment | an application's workloads |

**Teams are for people and branches are for workloads.** A Team binding gives its
workload members no role. A branch survives what a Team would not: the platform gives a
recreated workload a new User, which is in no Team, while its branch stays the same. An application's migration declares its own
branch's roles; a namespace's owner grants another repository's branch. See
[Teams for people, branches for workloads](../security/ownership-and-sharing.md#teams-for-people-branches-for-workloads).

## Namespaces

A namespace is a schema of the database, and a role on it applies to every table in it. Any
person can create a namespace whose name is free and becomes its owner. Registering a table into a missing namespace also
creates it: a person owns it; a workload's code repository branch owns it, so every
workload of that branch holds `editor` on it, and the people who manage that workload
manage the namespace's access. An application owns its namespace through its branch:
nobody grants anything for it to deploy. A namespace is visible to whoever holds a role
on it, can see at least one of its tables, or manages its creating workload; counts
show visible tables only. A role on a
namespace gives the table role of the same name on its current and future tables.
Revoking it removes that contribution; independent direct or Team bindings remain.

A namespace's bindings name a code repository branch to give workloads their role: every
workload of that branch holds it ([ADR 0029](../adr/api/0029-roles-for-a-branchs-workloads.md)). An
application's branch owns the namespace its migration creates, and the migration
declares its branch's other roles with `branch_access`; an owner grants another
repository's branch. This does not tie the namespace to that repository:
any branch can hold roles on any namespace.

A table is in exactly one namespace, which is its schema in the database
([ADR 0042](../adr/api/0042-a-namespace-is-a-database-schema.md)). An application shares part of
its tables by putting them in a namespace of their own and granting on it once; see
[Share some of an application's tables](../security/ownership-and-sharing.md#share-some-of-an-applications-tables).

A namespace is not tied to a project. Creating a table in it needs `tables.create`
(`editor` or `owner`), whatever project the caller runs. One namespace per application
is the recommended layout; see
[Namespaces and applications](../security/ownership-and-sharing.md#namespaces-and-applications).

## Labels

Labels classify resources and never authorize an operation. The catalog owns
unique label names, normalized slugs, and table links. Supported table PATCH
operations replace the label set. Inherited SDK add/remove-label actions remain
unsupported; consult the [capability reference](../reference/capabilities.md).

## Destructive operations

Deletion requires `tables.delete` on every affected table and retains lifecycle,
protection, and dependency checks. External deletion only unregisters its catalog
entry. Managed storage is dropped restrictively: unselected database dependents
cause failure rather than an unrestricted physical cascade. System and permission
tables cannot be registered as ordinary user tables. Direct application migration
connections are disabled in both runtime modes.

## Permissions during data execution

Data admission holds a shared catalog guard through physical work and catalog finalization on hosted backends. Permission/schema publication takes an exclusive guard and waits for affected admissions to finish. Reconciliation releases and reacquires admission before execution; it never upgrades a shared guard in place. Writes and statistics refresh on the same table also retain a table row lock through finalization. A run's starts and ends hold the shared guard with row locks on the update and its invocation; only admitting a plan, which registers its edges, takes the exclusive guard. SQLite retains its native writer guard even for reads because WAL readers alone do not fence revocation. Main Sequence identity and membership-cache ownership are unchanged. See [ADR 0012](../adr/api/0012-bounded-data-transfer-and-safe-retries.md) for the protocol and verification limits.
