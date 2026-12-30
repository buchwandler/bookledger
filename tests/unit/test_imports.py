from __future__ import annotations

import os
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

import pytest

from bookledger.imports import FileScanner


def make_epub(path: Path, title: str = "Unicode Fixture", language: str = "eng") -> None:
    container = (
        "<container xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>"
        "<rootfiles><rootfile full-path='OEBPS/content.opf'/></rootfiles></container>"
    )
    package = (
        "<package xmlns:dc='http://purl.org/dc/elements/1.1/' "
        "xmlns:opf='http://www.idpf.org/2007/opf'><metadata>"
        f"<dc:title>{title}</dc:title><dc:creator>Ada Lovelace</dc:creator>"
        f"<dc:language>{language}</dc:language><dc:identifier opf:scheme='ISBN'>9780000000000</dc:identifier>"
        "<meta name='calibre:series' content='Test Series'/></metadata></package>"
    )
    with ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", package)


def make_cbz(path: Path, comic_info: str) -> None:
    with ZipFile(path, "w") as archive:
        archive.writestr("ComicInfo.xml", comic_info)
        archive.writestr("page.png", b"not extracted")


def test_scanner_orders_unicode_and_extracts_four_formats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "books"
    root.mkdir()
    make_epub(root / "Ä Book.epub")
    (root / "book.PDF").write_bytes(b"pdf fixture")
    (root / "book.mobi").write_bytes(b"mobi fixture")
    make_cbz(
        root / "comic.cbz",
        "<ComicInfo><Title>Comic Fixture</Title><Writer>Grace Hopper</Writer>"
        "<LanguageISO>eng</LanguageISO><Series>Comics</Series><Number>3</Number></ComicInfo>",
    )
    (root / "notes.txt").write_text("not an ebook", encoding="utf-8")
    monkeypatch.setattr(
        "bookledger.imports.CalibreCLI.read_metadata",
        lambda _self, path: {
            "title": path.stem,
            "authors": ["Test Author"],
            "languages": ["eng"],
        },
    )

    evidence = FileScanner().scan(root)
    by_path = {item.relative_path: item for item in evidence}
    assert [item.relative_path for item in evidence] == sorted(
        by_path, key=lambda value: (value.casefold(), value)
    )
    assert {by_path[name].format for name in ("Ä Book.epub", "book.PDF", "book.mobi", "comic.cbz")} == {
        "epub",
        "pdf",
        "mobi",
        "cbz",
    }
    assert by_path["Ä Book.epub"].metadata["title"] == "Unicode Fixture"
    assert by_path["Ä Book.epub"].metadata["identifiers"]["isbn"] == "9780000000000"
    assert by_path["book.PDF"].metadata["title"] == "book"
    assert by_path["comic.cbz"].metadata["series_index"] == 3.0
    assert by_path["notes.txt"].action == "unsupported"
    assert all(by_path[name].sha256 for name in ("Ä Book.epub", "book.PDF", "book.mobi", "comic.cbz"))


def test_scanner_reports_symlinks_without_following_them(tmp_path: Path) -> None:
    root = tmp_path / "books"
    root.mkdir()
    outside = tmp_path / "outside.epub"
    make_epub(outside)
    link = root / "linked.epub"
    try:
        os.symlink(outside, link)
    except OSError as error:
        pytest.skip(f"symlink creation unavailable: {error}")

    evidence = FileScanner().scan(root)
    assert len(evidence) == 1
    assert evidence[0].action == "skipped_symlink"
    assert evidence[0].sha256 is None


def test_scanner_rejects_entity_declarations_and_large_metadata(tmp_path: Path) -> None:
    malicious = tmp_path / "malicious.cbz"
    make_cbz(
        malicious,
        '<!DOCTYPE ComicInfo [<!ENTITY x "expanded">]><ComicInfo><Title>&x;</Title></ComicInfo>',
    )
    result = FileScanner().scan(malicious)[0]
    assert result.action == "error"
    assert "entity declaration" in (result.error or "")


    utf16 = tmp_path / "utf16-dtd.cbz"
    with ZipFile(utf16, "w") as archive:
        archive.writestr(
            "ComicInfo.xml",
            '<!DOCTYPE ComicInfo [<!ENTITY x "expanded">]><ComicInfo><Title>&x;</Title></ComicInfo>'.encode("utf-16"),
        )
        archive.writestr("page.png", b"fixture")
    utf16_result = FileScanner().scan(utf16)[0]
    assert utf16_result.action == "error"
    assert "entity declaration" in (utf16_result.error or "")

    oversized = tmp_path / "oversized.cbz"
    make_cbz(oversized, f"<ComicInfo><Title>{'x' * 200}</Title></ComicInfo>")
    result = FileScanner(max_metadata_bytes=100).scan(oversized)[0]
    assert result.action == "error"
    assert "metadata size limit" in (result.error or "")


    too_many_entries = tmp_path / "many-archive-entries.cbz"
    make_cbz(too_many_entries, "<ComicInfo><Title>Fixture</Title></ComicInfo>")
    result = FileScanner(max_archive_entries=1).scan(too_many_entries)[0]
    assert result.action == "error"
    assert "too many entries" in (result.error or "")


def test_scanner_rejects_epub_package_path_traversal(tmp_path: Path) -> None:
    archive_path = tmp_path / "unsafe.epub"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr(
            "META-INF/container.xml",
            "<container><rootfiles><rootfile full-path='../outside.opf'/></rootfiles></container>",
        )
        archive.writestr("../outside.opf", "<package><metadata/></package>")

    result = FileScanner().scan(archive_path)[0]
    assert result.action == "error"
    assert "unsafe" in (result.error or "")



def test_scanner_reports_file_count_limit(tmp_path: Path) -> None:
    root = tmp_path / "many-files"
    root.mkdir()
    for name in ("one.txt", "two.txt", "three.txt"):
        (root / name).write_text(name, encoding="utf-8")

    evidence = FileScanner(max_entries=2).scan(root)
    errors = [item for item in evidence if item.action == "error"]
    assert len(errors) == 1
    assert "entry count exceeds" in (errors[0].error or "")
