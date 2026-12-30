from __future__ import annotations

import sys
from pathlib import Path

import pytest

from bookledger.backends.calibre.cli import CalibreCLI
from bookledger.errors import BookledgerError


def test_calibre_command_timeout_is_bounded() -> None:
    calibre = CalibreCLI(sys.executable, timeout=0.1)

    with pytest.raises(BookledgerError) as error:
        calibre._run(["-c", "import time; time.sleep(2)"])

    assert error.value.code == "calibre_timeout"




def test_ebook_meta_parser_keeps_authors_languages_and_identifiers() -> None:
    metadata = CalibreCLI.parse_ebook_meta(
        "Title : Unicode Fixture\n"
        "Author(s) : Ada Lovelace & Grace Hopper\n"
        "Languages : eng, deu\n"
        "Publisher : Example Press\n"
        "Series : Tests\n"
        "Series Index : 2.5\n"
        "Identifiers : isbn:9780000000000, mobi-asin:fixture-id\n"
    )

    assert metadata == {
        "title": "Unicode Fixture",
        "authors": ["Ada Lovelace", "Grace Hopper"],
        "languages": ["eng", "deu"],
        "publisher": "Example Press",
        "series": "Tests",
        "series_index": 2.5,
        "identifiers": {"isbn": "9780000000000", "mobi-asin": "fixture-id"},
    }

def test_list_records_can_request_optional_summary_columns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calibre = CalibreCLI()
    commands: list[list[str]] = []

    def run(arguments: list[str], library_path: Path | None = None):
        commands.append(arguments)
        return type("Result", (), {"stdout": '[{"id": 7, "*kind": "fiction"}]'})()

    monkeypatch.setattr(calibre, "custom_column_labels", lambda _: {"bl_id", "kind"})
    monkeypatch.setattr(calibre, "_run", run)
    records = calibre.list_records(tmp_path, "bl_id", ("kind",))

    assert records == [{"id": 7, "*kind": "fiction"}]
    assert "*bl_id" in commands[0][2]
    assert "*kind" in commands[0][2]


def test_calibre_command_output_limit_is_bounded() -> None:
    calibre = CalibreCLI(sys.executable, stdout_limit=32)

    with pytest.raises(BookledgerError) as error:
        calibre._run(["-c", "print('x' * 10000)"])

    assert error.value.code == "calibre_output_too_large"
