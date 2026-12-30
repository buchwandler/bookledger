# Recovery

## Initial local setup

`bookledger init --library PATH` creates the Bookledger config and local database. It does not initialize, write, or otherwise mutate the Calibre library. Verify the configured path with `bookledger doctor`.

## Calibre library path changes

A profile has a generated UUID independent of its display name and filesystem path. If a library is moved, use `bookledger profiles rebind PROFILE --library PATH` only after independently checking that the destination is the intended library. Rebinding updates the stored location without changing the profile UUID. It does not merge profiles or repair Calibre metadata.

## Local database

The database applies ordered, recorded SQLite migrations and enables foreign key enforcement and a bounded busy timeout. It uses SQLite's default rollback journal mode until filesystem capability checks justify WAL. Use `bookledger backup DIRECTORY` to create a consistent snapshot with SQLite's backup API. The bundle contains Bookledger SQLite state, config, artifact references, and a checksummed manifest. It does not contain Calibre books or artifact output bytes.

## Restore-check

Run `bookledger restore-check DIRECTORY` before using a backup. It verifies checksums, SQLite integrity, artifact references, profile UUID/backend bindings, and migration compatibility on a temporary database copy. It does not restore data or write to the live database, backup bundle, config, or Calibre library. A library path difference is a warning; a profile identity mismatch is incompatible. The backup bundle excludes Calibre's books and artifact output bytes, which require separate backups. Restore-check validates a candidate snapshot only and is not a restore command.

## Calibre availability

When the Calibre CLI is unavailable, `doctor` reports the limitation. Local catalog-only commands must remain available. Do not try to repair or directly edit Calibre's SQLite database. Never automatically replace a same-format file.


## Import application and journal recovery

`bookledger import PATH` is read-only. Inspect the saved evidence with `plan show` before running `plan apply`. Apply requires the configured stable-ID custom column to exist as single-value text. Create or inspect it separately with the explicit enrollment workflow. Apply rechecks the planned library path, every source fingerprint, edition revisions, candidate state, and format conflicts before creating the operation journal.

Each Calibre write has a durable step intent. New editions are added with duplicate-preserving behavior, then bound to their planned Bookledger UUID. Additional formats use `add_format --dont-replace`. After external steps, Bookledger rescans the library and commits edition representations and provenance links locally. Input files are never moved or deleted.

Use `bookledger operations list` and `operations show OPERATION_UUID` to inspect state. Run `operations recover OPERATION_UUID` for an unfinished import or enrollment. Recovery accepts observed matching format hashes and stable-ID values, then continues from the next step. If an interrupted add has no uniquely observable matching record, or an imported format has conflicting bytes, Bookledger stops for review rather than repeating the add or overwriting anything. A Calibre transformation that cannot be distinguished from an external edit may require manual reconciliation. The journal is a recovery aid, not a promise of universal rollback. The Bookledger lock cannot exclude Calibre GUI writes or other external processes.
