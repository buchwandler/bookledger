# ADR 0002: Stable edition identity

- Status: accepted for implementation


## Context

Calibre integer IDs are library-local and may change. One edition can have several formats, while translations and revisions must remain distinct. Identifiers and title similarity can be ambiguous.

## Decision

Assign UUIDs to Bookledger editions and bind them to a profile's Calibre record. Keep representations separate and retain observed hash history when bytes change. Detect duplicate UUID mirrors and require explicit review. Exact SHA-256 establishes equal bytes only. Do not equate editions from title, author, or ISBN alone. Never overwrite an existing same-format slot during ingestion. Keep conflicting incoming files outside the Calibre library and present a review conflict.

## Consequences

Catalog references remain stable across Calibre record renumbering. Identity resolution must support ambiguity rather than silently choose. A compatible Calibre custom text column may mirror the UUID only after explicit user approval; existing columns are inspected and never changed automatically.

## Validation

The phase-0 disposable-library test verifies one generated EPUB with PDF, MOBI, and CBZ formats, a text UUID custom column, machine-readable listing, search, and exact export hash. Duplicate UUID, translation, revised edition, and same-format conflict scenarios remain untested.
