# Namespaces

A Namespace groups MetaTables inside one Organization Environment. Its public
UID identifies the Namespace row. Its name is stripped and Unicode-casefolded
before persistence, so `Prices.Equities` and ` prices.equities ` resolve to the
same name. The catalog enforces one normalized name per Environment. A table
cannot be assigned to a Namespace belonging to a different Organization or
Environment.

The first internal catalog command returns the existing Namespace when the
normalized name is already present, or creates a new UID-owned row. Registration
and later assignment both check the table's Organization and Environment.
The unique database constraint protects against duplicate rows. Internal
commands also rename a Namespace under the same Environment lock and delete it
without deleting assigned MetaTables: the catalog foreign key unassigns those
tables, and no physical table or row is touched. A concurrent PostgreSQL
integration test remains pending.

Current implementation: [catalog repository](../../api/backend/persistence/catalog.py)
and [focused checks](../../tests/catalog/test_catalog_foundation.py). Historical
source: [Django Namespace model](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/models/base.py).

[ADR 0004](../adr/0004-namespace-grant-propagation.md) defines the
implemented internal additive grant behavior. Explicit Namespace grants are
stored by local Namespace UID and Django User or Team UID. Grant upserts copy
the current rights to all assigned MetaTables. Registration, later assignment,
and manual repropagation also copy current Namespace grants. Direct table
grants are separate. Revoking a Namespace grant, unlinking a table, or deleting
a Namespace leaves prior copied table grants in place, matching the additive
legacy rule. A later propagation updates the copy from the same source; it
does not overwrite a direct table grant. Counts distinguish assigned tables
from copied grant applications.

These are internal catalog commands. Permission admission and authenticated
endpoints still require application-owned principal context and the
application's operation rules. The copied grant evaluator is described in the
[permissions concept](../permissions/README.md).
