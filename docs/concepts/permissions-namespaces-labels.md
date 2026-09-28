# Permissions, namespaces, and labels

Authentication identifies the caller. The API separately resolves current
active application Team membership, then checks resource grants.
An SDK workload credential for storage does not confer a human's table access.

Table and namespace grants are keyed by public User or Team UIDs. A grant can
allow view or edit; edit implies view. List, graph, and search operations filter
out invisible resources. Object operations commonly return 404 for missing or
invisible records so they do not disclose resource existence.

Hosted requests carry SDK-verified caller identity. Local requests use the
authenticated SDK User. Both modes use the same grant predicates in the connected
catalog; no additional platform membership or policy row is needed for admission.

## Namespace propagation

Namespace list/detail reads require a view grant to the namespace or access to
at least one assigned table in the connected catalog. Namespace
counts and table pages include only visible tables. A namespace grant can expose
an empty namespace; a grant to a different resource does not expose it.

Namespace grants can be copied to existing and future member tables. This is
additive materialization. Revoking a namespace grant does not automatically erase
rights already copied onto tables. Review and revoke the table grants explicitly
when removing those rights. Moving a table between namespaces does not imply a
blanket revocation of existing table grants.

## Labels and public availability

Labels classify resources; they do not authorize operations. The catalog owns
catalog-wide unique label names and normalized slugs, and table links. Supported table PATCH operations
can replace the label set.

Grant repositories and namespace-management logic currently exist inside the
server. The inherited client grant, permission-inspection, and add/remove-label
actions do not have matching public HTTP routes. Their CLI forms are hidden and
fail before transport. Do not treat an internal repository method as a public
API feature; see the [capability reference](../reference/capabilities.md).

## Destructive operations

Deletion requires edit access, including access to every affected catalog table
in a cascade. Explicit confirmation and schema-management
protection overrides apply only to Alembic-managed tables; ordinary table
protection remains enforced. PostgreSQL cascade
can also affect database dependents outside the catalog, so the physical role's
privileges remain part of the operation's boundary. SQLite rejects a physical
drop with unselected dependent tables and drops selected children before parents;
cyclic dependencies require explicit migration handling.
