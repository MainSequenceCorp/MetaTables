# ADR 0003: Application-owned MetaTable object grants

Amended 2026-09-27: the owner clarified that Django's role ends after authenticating and proving the requesting User. MetaTables owns the Organization and Team permission context needed by its grants; no Django directory lookup participates in authorization.

Status: Accepted for Stage 1 implementation under the agreed extraction decision

Date: 2026-09-27

## Context

Django TS Manager stores per-object User and Team grants with content types and
numeric database IDs. The independent application will discard those TS grants
at the hard cut and own its own permission models. A platform-signed caller
assertion establishes the requesting User identity and release Environment.
MetaTables owns the context used by its grants.

## Decision

The independent catalog stores `MetaTableGrant` rows referencing a local
MetaTable UID and one external principal UID tagged `user` or `team`. A grant
has `can_view` and `can_edit`; edit implies view. One row per table and
principal is allowed. Deleting the local MetaTable cascades its grants. No
Django content type, numeric ID, or cross-database foreign key is used.

The local object predicate defaults to deny. It evaluates direct User grants
and Team grants against application-owned active Team membership for the actor's
Organization. It requires the actor's Organization and Environment to equal the
MetaTable's scope. A matching edit grant permits both edit and view. A matching
view-only grant permits view only. Revocation deletes the local grant. The
application-owned Team membership model is defined by [ADR 0008](0008-local-actor-membership.md)
and implemented in the catalog. Its authorized management operations must be
completed before Team grants are exposed for mutation over HTTP. Callers must not construct
authorization facts from request-supplied headers or the workload User.

This ADR defines the first table-level grant layer only. It does not define
application administrator, operation admission, Namespace propagation,
TimeIndexTableUpdate grants, or membership provisioning and administration.
Those remain separate Stage 1 work. No data route may rely on this
predicate alone until its operation rules and trusted local context are present.

## Consequences and verification

A database uniqueness constraint prevents duplicate grants, and a check
constraint prevents edit without view. Grant mutations lock the owning
Environment and run in the caller's catalog transaction. Tests cover direct
and Team grants, Organization/Environment scope, revocation, and database
constraints. The application must repeat the same predicate in detail, list,
search, count, bulk, and agent-facing paths when those operations are built.
