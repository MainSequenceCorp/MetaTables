# ADR 0008: Application-owned actor membership

Status: Accepted for Stage 1 implementation

Date: 2026-09-27

## Context

The signed runtime assertion proves the requesting User UID and target
Environment UID. It does not carry MetaTables permissions, Organization
membership, or Team membership. MetaTables must authorize its own objects
without a Django directory request.

## Decision

MetaTables stores active Organization members, Teams, and Team memberships in
its catalog. It also stores the Environment-to-Organization binding in its
existing Environment policy. A hosted protected request verifies the caller assertion,
loads that Environment policy, requires an active local Organization member,
and derives active Team UIDs from local memberships. Missing local state denies
the request. The resulting actor context is evaluated against application-owned
object grants and operation rules. Request headers and the workload credential
cannot supply Organization or Team facts.

The application owns membership writes and revocation. Removing a hosted member,
deactivating a member in either mode, or removing Team membership affects the next
database-backed permission check. Deactivating
a Team removes all of its grant effects without deleting grant rows. User and
Team UIDs remain stable identifiers; this ADR does not create a Django lookup
or a second authentication mechanism.

This ADR establishes the internal catalog and request-admission boundary.
Administrative HTTP mutation routes, administrator roles, and onboarding
policy require their own explicit contracts before they are exposed.

## Consequences

ADR 0007's isolated local runtime admits the authenticated SDK User using the
SDK-resolved Organization and Environment. It requires no seeded membership or
Environment policy and writes no authorization records at startup. Existing
policy scope conflicts and explicitly inactive members still deny access;
Team membership and object grants remain application-owned and current.

All protected MetaTables routes use one actor-context dependency. They must
apply local operation admission and object predicates to detail, list, search,
count, bulk, and agent operations. No positive membership cache is used for
authorization. A missing catalog is an unavailable application state in either
mode. Hosted admission also requires an existing Environment policy.
