# MetaTables authorization ownership

The platform authenticates the requesting User and supplies a signed assertion
bound to that User, release, and Environment. The FastAPI service verifies the
assertion. It does not call Django for User or Team authorization facts.

This application owns operation rules, administrator behavior, User and Team
grants, sharing, and object visibility. Its catalog already stores local
MetaTable and Namespace grants keyed by principal UID. Internal permission
queries scope records to Organization and Environment before listing, counting,
or searching. [ADR 0008](../adr/0008-local-actor-membership.md) adds local
Organization members, Teams, and Team membership. A protected request maps its
asserted Environment UID to a local Environment policy in hosted mode, checks the User's active
local Organization membership, and loads active Team UIDs from this catalog.
The first protected route is the table detail contract validator. Team removal
or deactivation affects its next database-backed authorization check.

Membership provisioning and administrator HTTP mutation routes are still
unimplemented. Every subsequent protected operation must apply its own
operation rule and the relevant local object predicate. A release with no
Environment policy returns 503 in hosted mode; a hosted User without active local membership returns
403; an inaccessible table returns 404.
If a catalog connection fails during a protected data query, the API returns
503 with a generic message and no database error detail.

The isolated local runtime uses the authenticated SDK User, Organization, and
Environment directly, without creating policy or membership records. Current
Team membership and object grants still apply, as do explicitly inactive member
records and existing policy scope conflicts. See the
[local runtime guide](../operations/local_runtime.md).

The [signed caller proof](caller_assertions.md) establishes the User UID. It
does not contain a MetaTables grant. Physical DataSource connection material is
a separate storage integration, requested only after local authorization.
