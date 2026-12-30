# ADR 0003: Journal external Calibre operations

- Status: accepted for implementation


## Context

A SQLite transaction cannot atomically include a Calibre command. A process may exit after Calibre changes but before Bookledger commits the corresponding catalog rows. Calibre GUI writes can also race with Bookledger.

## Decision

Serialize Bookledger mutations per library. Before each external write, persist an operation and step intent with preconditions and intended change. Execute one bounded subprocess operation, inspect the resulting Calibre state, then commit observed results to SQLite. On interruption, recovery inspects actual library state and reconciles; it does not blindly repeat an add. Recheck hashes and target revision immediately before writes. Do not promise universal rollback. Report external Calibre writers as outside the Bookledger lock boundary.

## Consequences

Operations and recovery are durable, explicit user-facing concepts. Stale preconditions stop affected steps. Compensating actions are allowed only when evidence proves no intervening edits. Import plans remain immutable and are reapplied only if their recorded preconditions still hold.

## Validation

A basic disposable Calibre round trip is verified. Injected failures before and after external writes and local commits, including crash-after-add recovery, remain untested and are required before the journal/recovery implementation is considered verified.
