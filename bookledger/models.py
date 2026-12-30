from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

ArtifactStatus = Literal["available", "stale", "changed", "missing"]



class RepresentationDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: UUID
    edition_id: UUID
    format: str
    sha256: str | None = None
    size: int | None = None
    available: bool = True
    observed_at: datetime


class EditionDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: UUID
    library_id: UUID
    calibre_record_id: str | None = None
    title: str
    authors: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()
    publisher: str | None = None
    identifiers: dict[str, str] = Field(default_factory=dict)
    series: str | None = None
    series_index: float | None = None
    tags: tuple[str, ...] = ()
    kind: str | None = None
    representations: tuple[RepresentationDTO, ...] = ()
    revision: int = 0
    status: str = "active"

class SearchPageDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    total: int
    limit: int
    offset: int
    items: tuple[EditionDTO, ...]


class ResolvedRepresentationDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    edition_id: UUID
    representation_id: UUID
    format: str
    sha256: str
    size: int | None = None
    path: Path
    cached: bool


class ArtifactDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: UUID
    edition_id: UUID
    source_representation_id: UUID
    source_sha256: str
    kind: str
    producer: str
    producer_version: str | None = None
    format: str | None = None
    uri: str
    sha256: str
    size: int
    language: str | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    status: ArtifactStatus
    created_at: datetime


class ArtifactVerificationDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    artifact: ArtifactDTO
    source_current: bool
    output_current: bool
    observed_source_sha256: str | None = None
    observed_output_sha256: str | None = None

class JsonEnvelope(BaseModel):
    schema_version: int = 1
    command: str
    data: dict[str, Any] = Field(default_factory=dict)
    warnings: tuple[str, ...] = ()
