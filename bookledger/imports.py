from __future__ import annotations

import hashlib
import os
import re
import stat
import struct
import unicodedata
import xml.etree.ElementTree as ET
import zlib
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from zipfile import BadZipFile, ZipFile, ZipInfo

from bookledger.backends.calibre.cli import CalibreCLI
from bookledger.errors import BookledgerError, NotFoundError

SUPPORTED_FORMATS = {"epub", "pdf", "mobi", "cbz"}
MAX_INPUT_BYTES = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 10_000
MAX_ARCHIVE_DIRECTORY_BYTES = 16 * 1024 * 1024
MAX_IMPORT_ENTRIES = 10_000
MAX_DIRECTORY_DEPTH = 64
MAX_METADATA_BYTES = 1024 * 1024


class MetadataReader(Protocol):
    def read_metadata(self, path: Path) -> dict[str, Any]: ...


@dataclass(frozen=True)
class FileEvidence:
    path: str
    relative_path: str
    action: str
    format: str | None = None
    size: int | None = None
    sha256: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    parser: str | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class _FileEnumerationLimit(Exception):
    pass


class FileScanner:
    def __init__(
        self,
        calibre: MetadataReader | None = None,
        max_input_bytes: int = MAX_INPUT_BYTES,
        max_archive_entries: int = MAX_ARCHIVE_ENTRIES,
        max_metadata_bytes: int = MAX_METADATA_BYTES,
        max_entries: int = MAX_IMPORT_ENTRIES,
        max_directory_depth: int = MAX_DIRECTORY_DEPTH,
        max_archive_directory_bytes: int = MAX_ARCHIVE_DIRECTORY_BYTES,
    ) -> None:
        self.calibre = calibre or CalibreCLI()
        self.max_input_bytes = max_input_bytes
        self.max_archive_entries = max_archive_entries
        self.max_metadata_bytes = max_metadata_bytes
        self.max_entries = max_entries
        self.max_directory_depth = max_directory_depth
        self.max_archive_directory_bytes = max_archive_directory_bytes

    @staticmethod
    def _sort_key(path: str) -> tuple[str, str]:
        normalized = unicodedata.normalize("NFKC", path)
        return normalized.casefold(), path

    def _enumerate(self, requested: Path) -> list[tuple[Path, str, str | None]]:
        if requested.is_symlink():
            return [(requested.absolute(), requested.name, "symlink")]
        if requested.is_file():
            return [(requested.resolve(), requested.name, None)]
        if not requested.is_dir():
            raise NotFoundError(f"Import path is not a file or directory: {requested}")

        root = requested.resolve()
        found: list[tuple[Path, str, str | None]] = []
        visited_entries = 0

        def add(candidate: Path, relative: str, error: str | None) -> None:
            if len(found) >= self.max_entries:
                raise _FileEnumerationLimit
            found.append((candidate, relative, error))

        def visit(directory: Path, depth: int) -> None:
            nonlocal visited_entries
            if depth > self.max_directory_depth:
                add(directory, directory.relative_to(root).as_posix(), "directory depth limit exceeded")
                return
            ordered: list[os.DirEntry[str]] = []
            with os.scandir(directory) as entries:
                for entry in entries:
                    ordered.append(entry)
                    if len(ordered) > self.max_entries:
                        raise _FileEnumerationLimit
            ordered.sort(key=lambda entry: self._sort_key(entry.name))
            for entry in ordered:
                visited_entries += 1
                if visited_entries > self.max_entries:
                    raise _FileEnumerationLimit
                candidate = Path(entry.path)
                relative = candidate.relative_to(root).as_posix()
                if entry.is_symlink():
                    add(candidate, relative, "symlink")
                elif entry.is_dir(follow_symlinks=False):
                    visit(candidate, depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    add(candidate, relative, None)
                else:
                    add(candidate, relative, "unsupported file type")

        try:
            visit(root, 0)
        except _FileEnumerationLimit:
            found.append((root, ".", f"filesystem entry count exceeds the {self.max_entries}-entry import limit"))
        return sorted(found, key=lambda item: self._sort_key(item[1]))

    @staticmethod
    def _hash(path: Path, max_bytes: int) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                size += len(block)
                if size > max_bytes:
                    raise ValueError(f"file exceeds the {max_bytes}-byte input limit")
                digest.update(block)
        return digest.hexdigest(), size

    @staticmethod
    def _local_name(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].casefold()

    @staticmethod
    def _xml(data: bytes, label: str) -> ET.Element:
        if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", data.replace(b"\x00", b""), re.IGNORECASE):
            raise ValueError(f"{label} contains a forbidden DTD or entity declaration")
        return ET.fromstring(data)

    def _member(self, archive: ZipFile, info: ZipInfo, label: str) -> bytes:
        if info.file_size > self.max_metadata_bytes:
            raise ValueError(f"{label} exceeds the metadata size limit")
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ValueError(f"{label} is a symbolic link")
        with archive.open(info, "r") as stream:
            data = stream.read(self.max_metadata_bytes + 1)
        if len(data) > self.max_metadata_bytes:
            raise ValueError(f"{label} exceeds the metadata size limit")
        return data

    def _check_archive_bounds(self, path: Path) -> None:
        file_size = path.stat(follow_symlinks=False).st_size
        tail_size = min(file_size, 22 + 65_535)
        with path.open("rb") as stream:
            stream.seek(file_size - tail_size)
            tail = stream.read(tail_size)
        signature = b"PK\x05\x06"
        position = tail.rfind(signature)
        end_record: tuple[int, int, int, int, int, int, int, int] | None = None
        while position >= 0:
            if position + 22 <= len(tail):
                values = struct.unpack_from("<4s4H2LH", tail, position)
                if position + 22 + values[7] == len(tail):
                    end_record = values
                    break
            position = tail.rfind(signature, 0, position)
        if end_record is None:
            raise ValueError("ZIP archive has no valid end-of-directory record")
        _, disk, central_disk, entries_on_disk, entries_total, central_size, central_offset, _ = end_record
        if disk != 0 or central_disk != 0 or entries_on_disk != entries_total:
            raise ValueError("multi-disk ZIP archives are not supported")
        if entries_total == 0xFFFF or central_size == 0xFFFFFFFF or central_offset == 0xFFFFFFFF:
            locator_position = position - 20
            if locator_position < 0 or tail[locator_position : locator_position + 4] != b"PK\x06\x07":
                raise ValueError("ZIP64 archive has no valid locator")
            _, start_disk, zip64_offset, disk_count = struct.unpack_from("<4sLQL", tail, locator_position)
            if start_disk != 0 or disk_count != 1:
                raise ValueError("multi-disk ZIP64 archives are not supported")
            with path.open("rb") as stream:
                stream.seek(zip64_offset)
                zip64_record = stream.read(56)
            if len(zip64_record) != 56:
                raise ValueError("ZIP64 end-of-directory record is truncated")
            zip64_values = struct.unpack("<4sQ2H2L4Q", zip64_record)
            if zip64_values[0] != b"PK\x06\x06":
                raise ValueError("ZIP64 end-of-directory record is invalid")
            _, record_size, _, _, disk, central_disk, entries_on_disk, entries_total, central_size, central_offset = zip64_values
            if record_size < 44 or disk != 0 or central_disk != 0 or entries_on_disk != entries_total:
                raise ValueError("multi-disk or malformed ZIP64 archives are not supported")
        if entries_total > self.max_archive_entries:
            raise ValueError("ZIP archive contains too many entries")
        if central_size > self.max_archive_directory_bytes:
            raise ValueError("ZIP archive directory exceeds its size limit")
        if central_offset + central_size > file_size:
            raise ValueError("ZIP archive directory points outside the file")

    @staticmethod
    def _text(element: ET.Element) -> str:
        return " ".join("".join(element.itertext()).split())

    @staticmethod
    def _identifier(metadata: dict[str, Any], scheme: str | None, value: str) -> None:
        cleaned = value.strip()
        if not cleaned:
            return
        normalized_scheme = (scheme or "identifier").strip().casefold()
        if normalized_scheme in {"isbn", "isbn-10", "isbn-13"}:
            normalized_scheme = "isbn"
        metadata.setdefault("identifiers", {})[normalized_scheme] = cleaned

    def _epub_metadata(self, path: Path) -> dict[str, Any]:
        self._check_archive_bounds(path)
        with ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > self.max_archive_entries:
                raise ValueError("EPUB archive contains too many entries")
            container_info = archive.getinfo("META-INF/container.xml")
            container = self._xml(self._member(archive, container_info, "EPUB container.xml"), "EPUB container.xml")
            rootfile = next(
                (element for element in container.iter() if self._local_name(element.tag) == "rootfile"),
                None,
            )
            if rootfile is None or not rootfile.attrib.get("full-path"):
                raise ValueError("EPUB container has no package document")
            package_name = rootfile.attrib["full-path"]
            package_path = PurePosixPath(package_name)
            if package_path.is_absolute() or ".." in package_path.parts or "\0" in package_name:
                raise ValueError("EPUB package document path is unsafe")
            package_info = archive.getinfo(package_name)
            package = self._xml(self._member(archive, package_info, "EPUB package document"), "EPUB package document")

        metadata_element = next(
            (element for element in package.iter() if self._local_name(element.tag) == "metadata"),
            None,
        )
        if metadata_element is None:
            raise ValueError("EPUB package has no metadata element")
        result: dict[str, Any] = {}
        for element in metadata_element:
            name = self._local_name(element.tag)
            value = self._text(element)
            if not value:
                continue
            if name == "title" and "title" not in result:
                result["title"] = value
            elif name == "creator":
                result.setdefault("authors", []).append(value)
            elif name == "language":
                result.setdefault("languages", []).append(value)
            elif name == "publisher" and "publisher" not in result:
                result["publisher"] = value
            elif name == "identifier":
                scheme = element.attrib.get("{http://www.idpf.org/2007/opf}scheme") or element.attrib.get("scheme")
                self._identifier(result, scheme, value)
            elif name == "meta":
                property_name = element.attrib.get("name", "").casefold()
                content = element.attrib.get("content", "").strip()
                if property_name == "calibre:series" and content:
                    result["series"] = content
                elif property_name == "calibre:series_index" and content:
                    try:
                        result["series_index"] = float(content)
                    except ValueError:
                        pass
        return result

    def _cbz_metadata(self, path: Path) -> dict[str, Any]:
        self._check_archive_bounds(path)
        with ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > self.max_archive_entries:
                raise ValueError("CBZ archive contains too many entries")
            matches = [
                info
                for info in infos
                if "/" not in info.filename and info.filename.casefold() == "comicinfo.xml"
            ]
            if not matches:
                return {}
            if len(matches) > 1:
                raise ValueError("CBZ archive contains multiple ComicInfo.xml files")
            root = self._xml(self._member(archive, matches[0], "ComicInfo.xml"), "ComicInfo.xml")
        result: dict[str, Any] = {}
        authors: list[str] = []
        for element in root:
            name = self._local_name(element.tag)
            value = self._text(element)
            if not value:
                continue
            if name == "title":
                result["title"] = value
            elif name in {"writer", "penciller", "inker", "colorist", "letterer"}:
                authors.append(value)
            elif name in {"publisher", "imprint"} and "publisher" not in result:
                result["publisher"] = value
            elif name in {"languageiso", "language"}:
                result.setdefault("languages", []).append(value)
            elif name == "series":
                result["series"] = value
            elif name in {"number", "count"} and "series_index" not in result:
                try:
                    result["series_index"] = float(value)
                except ValueError:
                    pass
            elif name in {"isbn", "ean"}:
                self._identifier(result, "isbn", value)
        if authors:
            result["authors"] = authors
        return result

    def scan(self, path: Path) -> list[FileEvidence]:
        requested = path.expanduser()
        if not requested.exists() and not requested.is_symlink():
            raise NotFoundError(f"Import path does not exist: {requested}")
        try:
            entries = self._enumerate(requested)
        except OSError as error:
            raise BookledgerError("import_enumeration_failed", f"Could not enumerate import path: {requested}") from error
        evidence: list[FileEvidence] = []
        for file_path, relative_path, enumeration_error in entries:
            if enumeration_error is not None:
                evidence.append(
                    FileEvidence(str(file_path), relative_path, "skipped_symlink" if enumeration_error == "symlink" else "error", error=enumeration_error)
                )
                continue
            file_format = file_path.suffix.lstrip(".").casefold()
            if file_format not in SUPPORTED_FORMATS:
                evidence.append(FileEvidence(str(file_path), relative_path, "unsupported", format=file_format or None))
                continue
            try:
                before = file_path.stat(follow_symlinks=False)
                if not stat.S_ISREG(before.st_mode):
                    raise ValueError("input is not a regular file")
                if before.st_size > self.max_input_bytes:
                    raise ValueError(f"file exceeds the {self.max_input_bytes}-byte input limit")
                digest, size = self._hash(file_path, self.max_input_bytes)
                after = file_path.stat(follow_symlinks=False)
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                    after.st_dev,
                    after.st_ino,
                    after.st_size,
                    after.st_mtime_ns,
                ) or size != after.st_size:
                    raise ValueError("file changed while it was being fingerprinted")
                if file_format == "epub":
                    metadata = self._epub_metadata(file_path)
                    parser = "epub-opf"
                elif file_format == "cbz":
                    metadata = self._cbz_metadata(file_path)
                    parser = "comicinfo-xml"
                else:
                    metadata = self.calibre.read_metadata(file_path)
                    parser = "ebook-meta"
                metadata_stat = file_path.stat(follow_symlinks=False)
                if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                    metadata_stat.st_dev,
                    metadata_stat.st_ino,
                    metadata_stat.st_size,
                    metadata_stat.st_mtime_ns,
                ):
                    raise ValueError("file changed while metadata was being extracted")
                evidence.append(
                    FileEvidence(
                        str(file_path),
                        relative_path,
                        "candidate",
                        file_format,
                        size,
                        digest,
                        metadata,
                        parser,
                    )
                )
            except (
                OSError,
                ValueError,
                BadZipFile,
                KeyError,
                ET.ParseError,
                RuntimeError,
                BookledgerError,
                struct.error,
                zlib.error,
                EOFError,
                NotImplementedError,
                RecursionError,
            ) as error:
                try:
                    size = file_path.stat(follow_symlinks=False).st_size
                except OSError:
                    size = None
                evidence.append(
                    FileEvidence(
                        str(file_path),
                        relative_path,
                        "error",
                        file_format,
                        size,
                        error=str(error),
                    )
                )
        return evidence
