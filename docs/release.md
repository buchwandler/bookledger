# Release and distribution

## Supported validation scope

Bookledger requires Python 3.11 or newer. The configured CI matrix runs unit tests and CLI startup checks on Python 3.11, 3.12, and 3.13 on Linux and Windows. Packaging checks build both a wheel and source distribution, validate metadata with Twine, and install the wheel in a fresh virtual environment.

The disposable Calibre integration suite is separate from the unit matrix. The current development environment validated Calibre 9.14. Other Calibre versions and Termux are not validated. The manual integration workflow requires an isolated self-hosted Linux runner labelled `calibre-9.14`; its `calibre-integration` environment should require maintainer approval. The tests use disposable fixtures and must not be pointed at a real library.

## Local release checks

From the repository root, install the test extra, then run:

```text
python -m pytest -q
python -m pytest -q tests/integration
ruff check .
pyright
pre-commit run --all-files
python -m build
twine check dist/*
```

A successful build creates one wheel and one source distribution under `dist/`. Run the CLI smoke check from a fresh environment before preparing a release. Do not copy Bookledger SQLite files directly while they are live. Use the `backup` command for a consistent local database snapshot, and back up Calibre separately.

## PyPI trusted publishing

The `publish.yml` workflow runs only for a published GitHub release. It repeats unit, pre-commit, build, and metadata checks, then publishes with GitHub Actions OIDC through PyPI trusted publishing. It does not use a stored PyPI API token. The publish job is gated by the GitHub environment named `pypi`.

Before enabling a release:

1. Verify the PyPI project name and repository identity. No name or trademark clearance is implied by this workflow.
2. Configure a PyPI trusted publisher for the exact GitHub owner, repository, workflow file `publish.yml`, and environment `pypi`.
3. Protect the GitHub `pypi` environment with maintainer review and restrict who can publish releases.
4. Review the release tag and source tree, run the documented checks, and obtain explicit authorization before publishing.

No release or publication is performed by these repository changes. A published GitHub release is the workflow's external publication trigger.
