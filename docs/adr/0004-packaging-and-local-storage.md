# ADR 0004: Flat Python distribution and local storage

- Status: accepted for implementation


## Context

The first release is a local-first CLI and typed Python API. It should work without Buchwandler runtime packages, a server, network access, or an LLM.

## Decision

Use one flat Python package and setuptools with setuptools_scm dynamic versioning. The proposed Python floor is 3.11 and must be checked against the supported OS and Calibre matrix before release. Use Typer, Rich, Pydantic v2, platformdirs, and stdlib sqlite3, hashlib, subprocess, and tomllib. Keep service/domain logic independent from the CLI and subprocess adapter. Store the database in platformdirs data storage, enable foreign keys and busy timeout, and use WAL only on supported local filesystems. Resolve configured relative paths from the config file location.

## Consequences

The local database is not placed on cloud-sync or network shares. No credentials are stored in config or logs. Runtime dependencies remain minimal. Packaging name availability and PyPI publication require separate checks and approval; this ADR does not authorize publication.

## Validation

The actual tool environment is Python 3.13.17. Package and platform matrix checks are pending implementation. No Calibre version could be observed locally.
