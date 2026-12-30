# Python API

The supported facade is `bookledger.library.Library`. It uses the same configured profile and local database as the CLI. The typed DTOs are Pydantic models in `bookledger.models`.

```python
from pathlib import Path

from bookledger.library import Library

library = Library(config_path=Path("~/.config/bookledger/config.toml").expanduser(), profile="personal")
page = library.search("The Left Hand of Darkness", language="eng", file_format="epub")
edition = library.get(str(page.items[0].id))
resolved = library.resolve(str(edition.id), "epub")

artifact = library.register_artifact(
    edition_id=str(edition.id),
    source_representation_id=str(resolved.representation_id),
    source_sha256=resolved.sha256,
    kind="audiobook",
    producer="ttsforge",
    uri=Path("The Left Hand of Darkness.m4b"),
    producer_version="0.5.6",
    file_format="m4b",
    language="eng",
    voice="voice-name",
)
```

`Library.search(...)` returns `SearchPageDTO` with `EditionDTO` items. `get(...)` returns one `EditionDTO`. `resolve(...)` returns a `ResolvedRepresentationDTO` containing the verified file path and representation hash. `register_artifact(...)` returns an `ArtifactDTO`. `list_artifacts(...)` returns a tuple of artifact DTOs, and `verify_artifact(...)` returns an `ArtifactVerificationDTO`.

Constructing or importing `Library` does not initialize a database, scan Calibre, create files, or write to Calibre. Search and get read the local Bookledger snapshot and need an initialized database. Resolve may export a Calibre format and create a private local cache file. Artifact registration reads and fingerprints the source and output files, then writes only Bookledger's SQLite database. Artifact verification reads and hashes the referenced files, then updates only the local artifact status. It never rewrites or removes a file.

The facade does not import or depend on TTSForge. Use a standard resolved EPUB path with TTSForge's `convert` command, or use its `narration create` and `narration render` commands for additional voice setups. Register each output separately. The optional alignment-manifest argument accepts a local file; Bookledger fingerprints and stores the reference but does not parse or interpret alignment data.

The facade and DTOs are public within Bookledger's current `0.x` API. They are typed and documented, but may receive incompatible changes before `1.0`. Input, lookup, and policy failures use `BookledgerError` subclasses; callers can inspect `code`, `message`, and `exit_code` for CLI-equivalent handling. Storage failures and invalid stored data may also surface as SQLite or Pydantic validation errors.
