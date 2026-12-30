from __future__ import annotations

from pathlib import Path
from typing import Any

from bookledger.artifacts import ArtifactService
from bookledger.catalog.service import CalibreAdapter, CatalogService
from bookledger.config import Profile, default_database_path, load_config
from bookledger.errors import ConfigError
from bookledger.models import (
    ArtifactDTO,
    ArtifactVerificationDTO,
    EditionDTO,
    ResolvedRepresentationDTO,
    SearchPageDTO,
)
from bookledger.storage.db import Database


class Library:
    """Typed facade for one configured Bookledger library profile.

    Construction and import do not initialize storage, scan Calibre, or write any files.
    Individual methods document their own filesystem and local-database effects.
    """

    def __init__(
        self,
        config_path: Path | None = None,
        profile: str | None = None,
        database_path: Path | None = None,
        *,
        calibre: CalibreAdapter | None = None,
    ) -> None:
        config = load_config(config_path, profile)
        selected_profile = config.profile
        if selected_profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        self.profile: Profile = selected_profile
        self.database = Database(database_path or default_database_path())
        self._catalog = CatalogService(self.database, selected_profile, calibre)
        self._artifacts = ArtifactService(self.database, selected_profile)

    def search(
        self,
        query: str | None = None,
        *,
        language: str | None = None,
        file_format: str | None = None,
        kind: str | None = None,
        source: str | None = None,
        collection: str | None = None,
        ownership: str | None = None,
        tag: str | None = None,
        status: str | None = None,
        artifact_available: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> SearchPageDTO:
        result = self._catalog.search(
            query=query,
            language=language,
            file_format=file_format,
            kind=kind,
            source=source,
            collection=collection,
            ownership=ownership,
            tag=tag,
            status=status,
            artifact_available=artifact_available,
            limit=limit,
            offset=offset,
        )
        return SearchPageDTO.model_validate(result)

    def get(self, edition_id: str) -> EditionDTO:
        return EditionDTO.model_validate(self._catalog.show(edition_id))

    def resolve(
        self,
        edition_id: str,
        file_format: str,
        output_dir: Path | None = None,
        *,
        allow_fallback: bool = False,
    ) -> ResolvedRepresentationDTO:
        result = self._catalog.resolve(edition_id, file_format, output_dir, allow_fallback)
        return ResolvedRepresentationDTO.model_validate(result)

    def register_artifact(
        self,
        edition_id: str,
        source_representation_id: str,
        source_sha256: str,
        kind: str,
        producer: str,
        uri: str | Path,
        *,
        producer_version: str | None = None,
        file_format: str | None = None,
        language: str | None = None,
        voice: str | None = None,
        alignment_manifest: str | Path | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ArtifactDTO:
        return self._artifacts.register(
            edition_id,
            source_representation_id,
            source_sha256,
            kind,
            producer,
            uri,
            producer_version=producer_version,
            file_format=file_format,
            language=language,
            voice=voice,
            alignment_manifest=alignment_manifest,
            metadata=metadata,
        )

    def list_artifacts(self, edition_id: str | None = None) -> tuple[ArtifactDTO, ...]:
        return self._artifacts.list(edition_id)

    def verify_artifact(self, artifact_id: str) -> ArtifactVerificationDTO:
        return self._artifacts.verify(artifact_id)
