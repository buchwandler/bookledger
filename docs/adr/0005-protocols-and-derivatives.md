# ADR 0005: Defer unverified protocols and track file derivatives

- Status: accepted for implementation


## Context

The brief defers KOSync, OPDS, and cross-media alignment until protocol behavior and real client interoperability are verified. TTSForge is a separate application and should not require a Python dependency in either direction.

## Decision

The initial CLI resolves an edition and representation to a real, hash-verified local file for external use. Bookledger stores derivative metadata and references, including source representation UUID and hash, output hash when available, producer/version, voice/language metadata, and availability. It does not own or rewrite artifact bytes. Only local file URIs are supported initially. A changed source marks derivatives potentially stale without deleting or modifying outputs. KOSync, OPDS, remote artifact fetching, and EPUB-to-audio position mapping are deferred.

## Consequences

TTSForge integration is a file and metadata contract, not an embedded generator or a claimed existing CLI command. Reading and listening progress remain independent unless a future validated mapping explicitly relates them.

## Validation

Inspect the installed TTSForge CLI and manifest before documenting concrete commands. Validate artifact hashes and staleness with local fixtures. No interoperability claim is made for deferred protocols.
