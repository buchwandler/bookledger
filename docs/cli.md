# CLI

All commands accept the global options `--profile`, `--config`, `--json`, `--no-color`, and `--verbose` where applicable. JSON responses use a schema-versioned envelope on stdout. Errors include a stable code and actionable message. Diagnostics go to stderr.

## Initial commands

```text
bookledger init --library PATH [--name PROFILE]
bookledger doctor
bookledger profiles list
bookledger profiles add NAME --library PATH [--calibredb EXECUTABLE] [--activate]
bookledger profiles rebind NAME --library PATH
bookledger version
```

`init` and profile management only write Bookledger config and local database state. They do not mutate Calibre. Rebinding is explicit and preserves the profile UUID. `doctor` skips Calibre library probes when `metadata.db` is absent because Calibre 9.14's `list` command initializes an empty directory.

Read-only catalog commands are available after initialization:

```text
bookledger scan
bookledger search [--query TEXT] [--language CODE] [--format FORMAT] [--kind KIND] [--source SOURCE] [--collection NAME] [--ownership KIND] [--tag TAG] [--status STATUS] [--artifact available|unavailable]
bookledger show EDITION_UUID_OR_PREFIX
bookledger resolve EDITION_UUID_OR_PREFIX --format FORMAT [--output-dir PATH] [--allow-fallback]
```

`scan` snapshots Calibre metadata and format fingerprints into local SQLite. It refuses to probe a library without `metadata.db`, does not write to Calibre, and retains changed-format history and missing-record tombstones. `search` and `show` use the local snapshot and work offline. `resolve` requires an exact requested format unless `--allow-fallback` is supplied, checks recorded loan expiry and source hashes, then exports with Calibre metadata updates disabled. The default destination is Bookledger's private user cache. If source bytes have changed since scanning, scan again before resolving.


Enrollment is plan-only by default and requires an explicit `--apply` to create or populate a compatible stable-ID column:

```text
bookledger enroll
bookledger enroll --apply
bookledger enroll --recover OPERATION_UUID
```

Enrollment reuses only a single-value text column with the configured lookup. It never replaces conflicting values or changes an existing column's type. Each Calibre write has a durable operation and step intent. `--recover` inspects Calibre state and reconciles interrupted writes before continuing. The Bookledger lock serializes Bookledger mutations but cannot exclude writes from Calibre's GUI or another external process.



## Import planning

```text
bookledger import PATH [--source SLUG] [--collection NAME] [--ownership KIND] [--kind KIND] [--reference REF]
bookledger plan show PLAN_UUID_OR_PREFIX
bookledger plan apply PLAN_UUID_OR_PREFIX [--confirm-group GROUP_ID]
```

`import` creates a saved, immutable plan and never moves or modifies input files or the Calibre library. Enumeration order is stable under Unicode normalization. Symlinks are reported and not followed; unsupported files and extraction errors remain visible in per-file evidence. EPUB metadata is read from the package document, PDF and MOBI metadata use the bounded `ebook-meta` command, and CBZ metadata comes from a root `ComicInfo.xml`. Archives are inspected without extraction.

Input files are limited to 2 GiB each, imports to 10,000 filesystem entries and 64 directory levels, ZIP archives to 10,000 entries and a 16 MiB central directory, and metadata members to 1 MiB. The plan records each path, size, SHA-256, parser, extracted metadata, proposed action, and target revision. Exact same-format byte repeats can be recognized; similar metadata and multi-format groups are review candidates, not an automatic merge. `--collection` requires `--source`, and `--source` requires an explicit `--ownership` value (use `unknown` when not known). `--reference` is an explicit purchase or batch identity. These options only save plan context; provenance is written only by `plan apply`. Apply rechecks file hashes, local revisions, candidate state, and the configured library path before any Calibre write. It never replaces a conflicting format.

## Provenance and operations

```text
bookledger sources add SLUG --name DISPLAY_NAME [--url URL]
bookledger sources list
bookledger collections add SOURCE_SLUG NAME [--reference REF] [--acquired-at ISO_TIMESTAMP]
bookledger collections list [--source SOURCE_SLUG]
bookledger collections show COLLECTION_UUID_OR_PREFIX
bookledger acquisitions add EDITION_UUID --source SLUG --ownership KIND [--collection NAME] [--acquired-at ISO_TIMESTAMP] [--expires-at ISO_TIMESTAMP] [--reference REF] [--format FORMAT]
bookledger acquisitions list [--edition EDITION_UUID]
bookledger operations list [--limit 1..100]
bookledger operations show OPERATION_UUID_OR_PREFIX
bookledger operations recover OPERATION_UUID
```

Source and collection creation is idempotent when supplied details agree. Acquisition dates require an ISO-8601 timezone. An acquisition `--reference` makes a repeated event idempotent; without one, each explicit `acquisitions add` call is a distinct event. Import application derives a stable batch event key from source context and file fingerprints when no `--reference` is supplied. Use a distinct reference for another legitimate purchase of the same bytes. `operations show` includes step intent and observed results. Recovery inspects Calibre before proceeding and will stop for review instead of retrying an ambiguous add or overwriting a format.

## Curation, duplicate review, audit and statistics

```text
bookledger classify [EDITION_UUID_OR_PREFIX] [--proposals JSON_FILE]
bookledger duplicates [--limit 1..5000]
bookledger review list [--status pending|accepted|rejected|all] [--limit N] [--offset N]
bookledger review show REVIEW_UUID_OR_PREFIX
bookledger review accept REVIEW_UUID_OR_PREFIX
bookledger review reject REVIEW_UUID_OR_PREFIX
bookledger audit
bookledger stats
```

`classify` creates review suggestions and never changes a classification on its own. Existing local classifications are explicit overrides. Evidence precedence is explicit classification, proposal source labelled verified metadata, embedded tags, filename hints, then default external suggestions. Proposal source labels are unverified claims. Proposal JSON is limited to 1 MiB and 1,000 entries. Its versioned shape is `{ "schema_version": 1, "proposals": [{ "edition_id": "UUID", "kind": "fiction", "reason": "...", "expected_revision": 0 }] }`. Kinds must be in the configured taxonomy or map through a configured alias. External proposals remain suggestions and are never trusted as instructions or applied automatically.
The optional proposal `source` field accepts `verified_metadata`, `embedded_metadata`, `filename_hint`, or `external_suggestion` and defaults to `external_suggestion`. A supplied source is a claim for ranking, not proof; it is displayed in the review evidence and still requires explicit acceptance.


Accepting a review checks its expected edition revision and records the local `kind` classification. A stale acceptance fails with a conflict and leaves the edition unchanged. Rejecting a review changes only the review status. Neither decision writes Calibre metadata. Duplicate reports show exact SHA-256 matches, likely edition candidates, fuzzy title/author candidates, and same-format byte conflicts. They never merge records, replace formats, or delete files.

`audit` reports findings without repairing them. It checks local metadata, representation history, provenance, loans, cache age, artifacts, and, only when an existing Calibre `metadata.db` is present, stable-ID bindings and the optional `#kind` summary. `stats` distinguishes available representation records, acquisition events, and distinct edition/source memberships. Language counts can count one edition more than once, and source or ownership acquisition counts can exceed the edition count.

Classification defaults can be customized per profile:

An explicit `import --kind` value is normalized through this taxonomy and rejected if it is not a configured kind or alias.

```toml
[profiles.personal.classification]
languages = ["eng", "deu"]
kinds = ["fiction", "textbook", "nonfiction", "comic", "manga", "other"]

[profiles.personal.classification.kind_aliases]
"graphic novel" = "comic"

[profiles.personal.classification.language_aliases]
english = "eng"
```

## Reading progress and history

```text
bookledger reading set REPRESENTATION_ID LOCATOR_TYPE LOCATOR_VALUE --status STATUS [--user KEY] [--fraction 0..1] [--expected-revision N] [--idempotency-key KEY]
bookledger reading show REPRESENTATION_ID [--user KEY]
bookledger reading list [--user KEY] [--limit N] [--offset N]
bookledger reading history REPRESENTATION_ID [--user KEY] [--limit N] [--offset N]
bookledger reading reset REPRESENTATION_ID --expected-revision N --confirm [--user KEY] [--idempotency-key KEY]
```

Reading state is local and scoped to a user key and one representation, not an edition title. `page` locators are positive, one-based integers; `audio-ms` locators are non-negative integers; `fraction` values are finite and in `[0, 1]`. `epub-cfi` and `koreader-xpointer` values are opaque, bounded strings. Status is always supplied explicitly. Current progress can move backward while furthest fraction remains unchanged. An existing state requires its current `--expected-revision`; a conflicting write returns a review/conflict error. Reusing an idempotency key with the same event is a no-op, and reusing it for different event data is rejected.

Reset requires both `--confirm` and the current expected revision. It returns the current state to unread at fraction zero and appends a reset event without deleting reading history. The default local user key is `default`; choose a different `--user` key for another person or client. Reading state is not included in other commands' public output or exports.

## Backup and restore-check

```text
bookledger backup NEW_DIRECTORY
bookledger restore-check BACKUP_DIRECTORY
```

`backup` refuses to overwrite an existing destination. It snapshots SQLite with the SQLite backup API, then stores the copied Bookledger config, a manifest of artifact references, and a checksummed bundle manifest containing the profile IDs, database schema version, and timestamp. The bundle does not include the Calibre library or artifact bytes. Back up those files separately, using a consistent Calibre maintenance window and the storage application's own safe backup procedure.

`restore-check` verifies bundle checksums, SQLite integrity, the artifact manifest, profile UUID/backend bindings, and migration compatibility by migrating a temporary copy in isolation. It never writes to the live database, current config, backup bundle, or Calibre library. A different configured library path is reported as a warning because a library may have been moved. An incompatible profile binding or schema returns exit code 4. This command checks a backup; it does not restore it.

## Artifact references and TTSForge

```text
bookledger artifacts register EDITION_UUID --source-representation REPRESENTATION_UUID --source-sha256 HASH --type audiobook --producer ttsforge --uri PATH [--producer-version VERSION] [--format m4b] [--language CODE] [--voice NAME] [--alignment-manifest PATH]
bookledger artifacts list [EDITION_UUID]
bookledger artifacts verify ARTIFACT_UUID_OR_PREFIX
```

Registration requires an existing active source representation, a matching SHA-256, and source bytes that still match the scanned representation. The output and optional alignment manifest must be existing local files. Bookledger stores their file URIs, hashes, sizes, producer information, language, voice, and optional manifest reference. The manifest is fingerprinted and referenced, not interpreted. Each registration creates a distinct artifact, so multiple narrations or versions can coexist. Only local paths and local `file:` URIs are accepted. Bookledger never fetches an artifact URI.

`artifacts verify` checks the newest available source representation of the same format and the registered output bytes. It updates only the local artifact status to `available`, `stale`, `changed`, or `missing`; it does not modify or delete either file. A changed or unavailable source marks the derivative stale. Search's `--artifact available|unavailable` filter uses the stored status, and the read-only audit reports known stale, changed, and missing references.

TTSForge's installed CLI was inspected at version `0.5.6+local`. The `ttsforge` entry point is declared by its project manifest, and the CLI exposes `convert SOURCE --output PATH`, plus `narration create`, `narration render`, and `narration list` for multiple voice setups. No Bookledger-specific handoff command or handoff manifest is part of that CLI. Bookledger uses ordinary resolved EPUB paths and ordinary TTSForge output files, without importing or invoking TTSForge. Use TTSForge's own `--json` mode only for its own CLI output, not as an undocumented Bookledger integration contract.

```bash
# Set SOURCE to the path returned by Bookledger resolve, and choose OUTPUT.
ttsforge convert "$SOURCE" --output "$OUTPUT" --engine ENGINE --target TARGET --voice VOICE --non-interactive --yes --json
bookledger artifacts register EDITION_UUID --source-representation REPRESENTATION_UUID \
  --source-sha256 SOURCE_SHA256 --type audiobook --producer ttsforge \
  --producer-version TTSFORGE_VERSION --format m4b --language eng --voice VOICE --uri "$OUTPUT"

# Additional TTSForge voice setup in an existing project.
ttsforge narration create PROJECT --name "Voice B" --engine ENGINE --target TARGET --voice VOICE_B --json
ttsforge narration render PROJECT NARRATION_ID --json
```

TTSForge's `convert` supports `--output`, `--engine`, `--target`, `--voice`, `--non-interactive`, `--yes`, and `--json`. Additional narrations use the public `narration create` and `narration render` commands. TTSForge project setup is separate from Bookledger artifact registration.

Configuration precedence is CLI option, environment, selected profile, then defaults. `BOOKLEDGER_CONFIG`, `BOOKLEDGER_PROFILE`, `BOOKLEDGER_LIBRARY_PATH`, `BOOKLEDGER_CALIBREDB`, `BOOKLEDGER_STABLE_ID_COLUMN`, and `BOOKLEDGER_DATABASE` are recognized. Relative library paths in TOML resolve from the config file directory. No credentials are accepted in config.
