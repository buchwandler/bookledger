# Architecture

This document records the first-release architecture decisions for Bookledger. The initial product is a local CLI and Python API. It does not include KOSync, OPDS, cross-media alignment, or an independent ebook store.

## Authority boundaries

Calibre is authoritative for ebook records, standard bibliographic fields, and managed ebook bytes. Bookledger stores local identity bindings, provenance, reviews, reading events, operation history, and derivative references in its own SQLite database. Catalog metadata imported from Calibre is a snapshot, not an alternate editable authority. See [ADR 0001](adr/0001-authority-boundaries.md).

## Identity

Bookledger edition UUIDs are stable public identities. Calibre numeric IDs are local bindings. Representations are distinct from editions, and exact byte equality does not prove bibliographic equivalence. Conflicting same-format bytes are never silently replaced. See [ADR 0002](adr/0002-stable-edition-identity.md).

## External writes and recovery

A SQLite transaction cannot include a Calibre write. The operation journal records intent and observed results. Recovery inspects actual Calibre state and reconciles instead of blindly retrying. Bookledger's lock does not exclude external Calibre GUI writes. See [ADR 0003](adr/0003-journal-and-recovery.md).

## Packaging and storage

Use a flat setuptools package, setuptools_scm dynamic versioning, platformdirs paths, and local SQLite. Python 3.11 is provisional. WAL is conditional on a supported local filesystem. See [ADR 0004](adr/0004-packaging-and-local-storage.md).

## Deferred protocols and derivatives

TTSForge integration uses ordinary local files: Bookledger resolves a local EPUB, and artifact registration records derivative references with source and output hashes. Inspection of the current TTSForge CLI found its `convert` and narration commands but no Bookledger-specific handoff command or manifest. Bookledger does not import or invoke TTSForge. Optional alignment manifests are fingerprinted and referenced, not interpreted. KOSync, OPDS, and cross-media alignment remain deferred until verified. See [ADR 0005](adr/0005-protocols-and-derivatives.md).

## Calibre capability status

The official `calibredb` manual documents machine-readable listing with `list --for-machine`, custom fields with `*field_name`, `add`, `add_format`, `custom_columns`, and `export`. The manual also documents that `add_format` replaces an existing format by default and that `export` updates metadata in exported files unless `--dont-update-metadata` is used. These are documentation findings, not claims about the installed executable.

Calibre 9.14 was available for implementation verification. On this version, `calibredb --with-library EMPTY_DIR list --for-machine` creates `metadata.db` in the empty directory. Therefore `doctor` checks for the Calibre database file first and skips CLI probes when it is absent, avoiding implicit library initialization. `tests/integration/test_calibre_capabilities.py` passed a disposable round trip with a generated EPUB, PDF, MOBI, and CBZ; `add_custom_column` and `set_custom`; `list --for-machine`; search; and export. The listed `formats` values are library file paths, so callers must normalize suffixes rather than treat them as format names. Export with `--dont-update-metadata` preserved the source EPUB SHA-256. This is evidence for one Calibre version and one fixture, not a supported-version matrix. The adapter must default to no replacement and preserve original input files.


The initial catalog slice now uses bounded `calibredb` subprocesses for read-only scan and hash-checked export. Local search and show read only SQLite snapshots; scan keeps changed bytes as separate representation history and tombstones missing Calibre records. Resolve requires explicit fallback, rejects expired loan-only access, and verifies both the source fingerprint and exported bytes. The disposable integration test also asserts that Bookledger scan and resolve leave Calibre `metadata.db` byte-for-byte unchanged. Unit tests cover tombstones, changed fingerprints, ambiguous UUID prefixes, loan expiry, fallback, subprocess timeouts, and output bounds.


Enrollment is plan-only unless the user passes `--apply`. It may create the configured custom column only when absent, and it reuses an existing column only when the installed Calibre reports a single-value text type. A durable operation and step intent are committed before each `add_custom_column` or `set_custom` write. Recovery rereads the column and record state, completes observed writes, resumes unchanged empty slots, and stops on conflicting values or changed local revisions. The profile-scoped file lock serializes Bookledger processes; external Calibre GUI writes remain outside that lock.



## Import planning

Import discovery is read-only and creates a saved SQLite plan with per-file path, size, streaming SHA-256, parser, extracted metadata, proposed action, and target revision. Enumeration is deterministic and bounded; symlinks are not followed. EPUB and CBZ metadata are read from bounded ZIP members without extraction, while PDF and MOBI metadata use the bounded Calibre `ebook-meta` subprocess. Archives and metadata have explicit entry and size limits. A matching title or identifier creates a review candidate only. It never silently binds a new representation to an existing edition; exact byte equality recognizes only an already-bound representation of the same format.

`plan apply` is the explicit external-write gate. It requires an existing compatible stable-ID column, refreshes the local catalog, rechecks source hashes and revisions, and refuses candidate or same-format byte conflicts. New records use Calibre's duplicate-preserving add behavior, then receive the planned stable UUID. New formats use `add_format --dont-replace`. Every external write is journaled before invocation. Recovery accepts only observed state and does not repeat an ambiguous add. Confirming a review-only group with no known candidate is an explicit user decision to create one new edition; groups with existing candidates or conflicting bytes remain blocked.

Applied source, collection, ownership, acquisition, and representation links are committed in the local database after Calibre state is rescanned. A stable batch event key prevents replaying the same import from duplicating an acquisition. An explicit external purchase reference distinguishes another legitimate purchase of the same bytes. Provenance commands can independently create sources and collections and record purchases or loans without modifying Calibre.

Reference: [calibredb command reference](https://manual.calibre-ebook.com/generated/en/calibredb.html).
