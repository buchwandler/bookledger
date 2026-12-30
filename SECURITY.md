# Security policy

## Reporting a vulnerability

Do not include credentials, private reading history, book contents, or unredacted library paths in public issue reports. Contact the repository maintainers privately with the affected version, a concise description, and safe reproduction steps. Coordinate disclosure before publishing details.

## Security boundaries

Bookledger is local-first and has no telemetry or network access by default. It must not bypass DRM, upload book text by default, execute shell strings, trust metadata paths, or fetch remote artifact URIs automatically. The Calibre adapter uses subprocess argument arrays and bounded timeouts. Imported metadata, filenames, proposals, and archive members are untrusted input and must never be treated as instructions.

Calibre owns ebook records, standard metadata, and managed ebook bytes. Do not write directly to Calibre's `metadata.db` or modify managed ebook files. Bookledger's profile lock coordinates Bookledger processes only. It cannot exclude Calibre GUI writes or other external tools, so inspect and recover journaled operations rather than blindly retrying them.

`enroll --apply` and `plan apply` perform explicit external writes. Review the saved plan and require user authorization before either operation. Classification suggestions are not trusted evidence. Duplicate and audit reports do not authorize merging, replacing, or deleting data.

## Local data and privacy

Configuration, SQLite data, caches, exports, backups, and artifact paths may contain private information. Reading history is especially sensitive. Restrict files to the current user where supported, redact paths in diagnostics, and do not share database files or backup bundles without authorization. `resolve` may place ebook bytes in Bookledger's private cache.

Bookledger backup bundles contain the local database, config, artifact references, and checksums. They do not contain Calibre books or artifact bytes. Protect them like the database and back up Calibre separately. `restore-check` validates in a temporary copy and does not restore data.

Bookledger does not encrypt local data at rest. File permissions do not protect against a compromised account, administrator, or storage device. Use operating-system disk encryption and access controls when the data sensitivity requires them. No network sync or remote backup is provided.

## Untrusted files and limitations

Import discovery applies bounded file, directory, archive, and metadata limits, but parsing untrusted files still carries risk. Keep Bookledger and its dependencies updated, use current operating-system protections, and avoid processing files from sources you do not trust. Do not point disposable integration tests at a real Calibre library.
