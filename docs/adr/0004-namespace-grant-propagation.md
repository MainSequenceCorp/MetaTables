# ADR 0004: Additive Namespace grant propagation

Status: Accepted for Stage 1 implementation under the agreed Namespace behavior

Date: 2026-09-27

## Context

The Django Namespace action copies its explicit User and Team grants to linked
tables. A later Namespace grant change or unlink does not delete table grants.
The independent application needs this additive behavior without confusing a
table's direct grants with copies created by Namespace propagation.

## Decision

Store explicit `NamespaceGrant` rows keyed by Namespace and external User or
Team UID. Copy each active Namespace grant into a separate
`MetaTableInheritedGrant` keyed by table, source Namespace UID, and principal.
The source UID is informational and has no foreign key: a copied grant survives
Namespace deletion or table unlink, as the existing additive behavior does.
Direct `MetaTableGrant` rows remain independent. The effective table predicate
is the union of direct and inherited grants. A direct revoke only removes the
direct row; a Namespace revoke stops future propagation but does not remove
copies already applied. A copied grant can be updated by a later explicit
propagation from the same Namespace. Editing either grant requires viewing.

Setting a Namespace grant propagates it to currently assigned tables in one
catalog transaction. Assigning a table to a Namespace (including registration)
propagates its current grants to that table. A manual propagation operation
reapplies all current grants. These routines lock the owning Environment to
serialize cooperating catalog mutations on PostgreSQL. They neither resolve
Team membership nor admit an HTTP operation; those stay in the trusted
application-owned principal context and operation rules.

## Verification

Tests must show copies are additive, direct grants survive propagation and
Namespace grant changes, reassignment does not leak across Environments, and
newly assigned tables receive current grants. Fresh migrations must match the
SQLAlchemy catalog metadata.
