# ADR 0005: Local UID-based labels

Status: Accepted for Stage 1 implementation under the agreed labeling ownership

Date: 2026-09-27

## Context

Django's shared labeling app links TS objects through content types and
integer IDs. The hard cut discards those records. The new application needs
its own labels for MetaTables and update nodes without copying the Django
content-type catalog.

## Decision

A local `Label` belongs to one Organization and has a public UID, normalized
name, slug, description, color, and active flag. Name normalization collapses
whitespace, while slug normalization follows Django's ASCII `slugify` shape.
Names and slugs are unique within an Organization. Separate link tables join
labels to MetaTables and update nodes by local UID and cascade on deletion.
The repository resolves active labels by UID or name, creates missing names
inside the catalog transaction, and provides additive, removal, and replace
operations. It checks the target and label Organization before linking. There
are no Django content types or integer IDs.

Local label mutations are internal. HTTP callers must pass the appropriate
local operation and object permission check before these commands run. Label
search results must filter objects by the same visibility predicate before
returning matches or counts. Search vectors and asynchronous refresh are a
separate decision.

## Verification

Tests cover normalization, Organization isolation, UID/name resolution,
add/remove/replace idempotency, link uniqueness, and cascade. Fresh Alembic
migration and schema-drift checks include the local label tables.
