# ADR 0001: Calibre and Bookledger authority boundaries

- Status: accepted for implementation


## Context

Bookledger must work offline and preserve acquisition, reading, and artifact history without becoming a competing ebook store. Calibre owns the managed ebook bytes and standard bibliographic metadata.

## Decision

Use Calibre as the authority for ebook records, formats, title, authors, publisher, languages, series, and standard identifiers. Use a separate Bookledger SQLite database for profile/library identity, stable edition IDs, representations and observed hashes, provenance, reviews, operation journals, reading state, and derivative references. Treat Bookledger's bibliographic fields as cached snapshots. Unknown provenance stays unknown. Scan may create provisional local IDs, but stable IDs are only mirrored into Calibre after explicit enrollment approval. Do not write Calibre's SQLite database or its managed paths directly.

## Consequences

Calibre can be absent while the Bookledger catalog and local history remain available. Calibre writes require a supported CLI adapter and external-operation journal. A scan is read-only with respect to Calibre. Rebuilding derived custom-column summaries must not replace Bookledger's authoritative records.

## Validation

Calibre 9.14 passed a disposable-library EPUB/PDF/MOBI/CBZ round trip in `tests/integration/test_calibre_capabilities.py`. This verifies one CLI version and fixture only; broader versions remain untested.
