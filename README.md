# Bookledger

Bookledger is a local-first CLI and Python toolkit for ebook provenance, curation, discovery, reading state, and derivative references. Calibre remains authoritative for ebook storage and standard bibliographic metadata. Bookledger stores local identity bindings, acquisition history, reviews, reading events, operation records, and artifact references in a separate SQLite database.

The first release is designed to work without a running server, LLM, TTSForge, or other Buchwandler package. A usable Calibre CLI is required for Calibre-backed operations. KOSync, OPDS, cross-media alignment, destructive merge, DRM circumvention, cloud sync, and ebook rendering are out of scope.

## Install for development

```bash
python -m pip install -e '.[test]'
```

## Initial workflow

```bash
bookledger init --library ~/Books/Calibre
bookledger doctor
bookledger profiles list
bookledger sources add humblebundle --name "Humble Bundle"
bookledger scan
bookledger enroll
bookledger enroll --apply
bookledger import ~/Downloads/python-bundle --source humblebundle --collection "Python Bundle 2026" --ownership purchased --kind textbook
bookledger plan show PLAN_UUID
bookledger plan apply PLAN_UUID
bookledger operations list
bookledger acquisitions list --edition EDITION_UUID
bookledger search --query "Some title"
bookledger resolve EDITION_UUID --format epub
```

`init` creates only Bookledger's configuration and local database. It does not initialize or change a Calibre library. `doctor` reports the Calibre executable, configured library, local schema, and pending operations.

`scan` updates only Bookledger's local catalog. `search` and `show` use that snapshot offline. `resolve` exports a hash-verified Calibre format and only uses another format when `--allow-fallback` is explicit.
`import PATH` only inspects supported local files and stores an immutable per-file plan. It does not move files, write to Calibre, or create provenance records. `plan apply` is the explicit write gate. It requires the configured stable-ID column to exist, so run `enroll --apply` first. Review-only groups with no known candidate can be grouped as a new edition only with `--confirm-group GROUP_ID`; candidate and byte-conflict groups remain blocked. Applied plans record source, collection, ownership, and representation links. Repeating the same batch is idempotent; use `--reference` to distinguish another legitimate purchase of the same bytes.

`classify` creates evidence-backed suggestions for explicit review. `review accept` checks the saved edition revision before applying a local classification. `duplicates` reports exact hashes and uncertain candidates without merging or deleting, while `audit` reports findings without repairing them. `stats` distinguishes editions, available formats, acquisitions, and source memberships.

`reading set REPRESENTATION_ID LOCATOR_TYPE LOCATOR_VALUE --status STATUS` stores private progress per user and representation. Updates to existing state require an expected revision. Backward movement preserves furthest progress, and confirmed resets append history instead of deleting it.
`artifacts register` records audiobook references and hashes without moving or rewriting their files. `artifacts verify` reports stale sources and changed outputs. The typed facade is `bookledger.library.Library`; see [Python API documentation](docs/python-api.md) for its DTOs and side-effect boundaries.
`backup` creates a checksummed bundle with the config and artifact references using SQLite's backup API. `restore-check` validates it and tests migrations on a temporary copy without changing live data. The bundle excludes Calibre books and artifact bytes, which must be backed up separately.



See [CLI reference](docs/cli.md), [architecture](docs/architecture.md), and [recovery notes](docs/recovery.md). The architecture notes distinguish verified Calibre 9.14 behavior from untested capabilities.


See the [security policy](SECURITY.md), [release and validation guide](docs/release.md), and packaged [Bookledger agent skill](bookledger/skills/bookledger/SKILL.md) for operational boundaries and contribution checks.
