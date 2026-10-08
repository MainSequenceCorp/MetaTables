# ADR 0020: The MetaTables Analyst reads as its requester

Status: Proposed.

Implementation status: not implemented. Every dependency is available and pinned:
platform ADR-0051 (requester-bound access, accepted and implemented 2026-10-06),
ms-tau-sdk 2.0.6 for the Analyst, and mainsequence 9.0.19, whose `User.get_requester()`
the API reads.

Owner: this repository. The Analyst's tools and the API's authorization change together.

Related decisions: [ADR 0019](0019-metatables-analyst-agent.md) (the Analyst; this
replaces its own Reader grants), [ADR 0017](../api/0017-hosted-request-identity.md)
(hosted caller identity), [ADR 0007](../api/0007-database-enforced-table-access.md) (each
User queries as their own database role) and
[ADR 0002](../api/0002-application-administration-and-table-ownership.md) (Reader and
Writer grants). Platform: ADR-0051, requester-bound access for workloads
([ms-tau-sdk#66](https://github.com/mainsequence-sdk/ms-tau-sdk/issues/66)).

## Context

ADR 0019 runs every Analyst tool under the Analyst's own identity, granted Reader on
chosen namespaces. Anyone who can use the Analyst reads what that identity can read, so a
person can read tables through the Analyst that they cannot read themselves. A manager
who can only read a table can also grant it to the Analyst and then share the Analyst,
which exposes the table to people its Writer never granted.

Platform ADR-0051 lets an application an Organization admin enables act for the person
whose request it serves, the requester, and nobody else. The platform finds the person in
its own records and signs them into each call; the Agent never handles a person's token.

## Decision

The Analyst holds no MetaTables grants and reads only as its requester. MetaTables
answers each Analyst call with exactly that person's access.

| Part | Rule |
| --- | --- |
| Enablement | The Analyst's resource declares `acts_for_requester: true`, which takes effect only when the pusher is an Organization admin. An admin can also set it on the Agent's workload User. |
| Requester | `current_requester()` (ms-tau-sdk) names the person the turn serves, or nobody: an Agent caller, the platform's own calls and local mode have none. |
| Calls | Every MetaTables call from a tool goes through `requester_client().call_release()` to the API release. The platform signs the API's own caller assertion with the Analyst as caller and the person as `requester` (UID and Teams). |
| Authorization | For a call that carries a requester, `User.get_requester()` (mainsequence SDK), the API authorizes against that person: their direct and Team grants. The requester claim never carries an admin flag, so an Organization admin reads through the Analyst only what they are granted. |
| SQL | `run-query` runs on the requester's own database role (ADR 0007), so the database enforces that person's grants and nothing parses SQL. |
| Reads only | The API refuses every write on a call that carries a requester. |
| No requester | Without a requester, or when the platform ends the binding (the turn ended, the access was removed, more than 24 hours passed), the tool says the request cannot be served and never falls back to the Analyst's own access. Holding no grants makes that fallback empty anyway. |
| Audit | Access history and logs record the requester as the actor and the Analyst as the caller. |

Local mode is unchanged: the local Analyst already runs as the developer.

## Consequences

- Nobody reads more through the Analyst than they can read directly, and sharing the
  Analyst shares no data. ADR 0019's per-Environment Reader grants for the Analyst, and
  the manager path to grant it, are no longer used.
- During a turn the Analyst's code reads with the requester's authority. ADR-0051 makes
  that an Organization admin's decision, and people who use the Analyst are told so.
- Agent callers get no answers, because they have no requester.
- Answers land only in the requester's chat history or Tasks, which only the requester
  and Organization admins can read (ADR-0051 section 6).
- The API changes once, for every requester-bound caller, not just the Analyst: a call
  that carries a requester is authorized against that person and read-only.
- On implementation, the Analyst paragraph of
  [Ownership and sharing](../../security/ownership-and-sharing.md#workload-users) and
  ADR 0019 change from "grant the Analyst Reader" to "the Analyst reads as you".

## Verification

Tests show that a person reads through the Analyst exactly what they read directly, on
every tool including `run-query`; that an Organization admin reads only their own grants
through it; that a write carrying a requester is refused; that a tool without a requester
or with an ended binding returns no data; and that an Agent caller gets no data.
