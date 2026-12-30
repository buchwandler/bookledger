from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from bookledger.errors import BookledgerError


@dataclass(frozen=True)
class CommandOutput:
    stdout: str
    stderr: str



@dataclass(frozen=True)
class CustomColumn:
    label: str
    name: str
    datatype: str
    is_multiple: bool

class CalibreCLI:
    def __init__(
        self,
        executable: str = "calibredb",
        timeout: float = 30,
        stdout_limit: int = 16 * 1024 * 1024,
        stderr_limit: int = 256 * 1024,
        ebook_meta_executable: str = "ebook-meta",
    ) -> None:
        self.executable = executable
        self.ebook_meta_executable = ebook_meta_executable
        self.timeout = timeout
        self.stdout_limit = stdout_limit
        self.stderr_limit = stderr_limit

    def _run(
        self,
        arguments: list[str],
        library_path: Path | None = None,
        executable_name: str | None = None,
    ) -> CommandOutput:
        selected_executable = executable_name or self.executable
        executable = shutil.which(selected_executable)
        if executable is None:
            raise BookledgerError(
                "calibre_unavailable",
                f"Calibre CLI not found: {selected_executable}. Install Calibre or select a usable executable.",
            )
        command = [executable]
        if library_path is not None:
            database = library_path / "metadata.db"
            if not database.is_file():
                raise BookledgerError(
                    "calibre_library_missing",
                    f"No Calibre metadata.db at {library_path}; refusing a command that could initialize it.",
                )
            command.extend(["--with-library", str(library_path)])
        command.extend(arguments)
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
            )
        except OSError as error:
            raise BookledgerError("calibre_start_failed", f"Could not start Calibre CLI: {error}") from error

        buffers = {"stdout": bytearray(), "stderr": bytearray()}
        limits = {"stdout": self.stdout_limit, "stderr": self.stderr_limit}
        oversized: set[str] = set()


        def kill_process() -> None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        def collect(name: str, stream: BinaryIO) -> None:
            limit = limits[name]
            try:
                while True:
                    chunk = stream.read(min(65536, limit + 1 - len(buffers[name])))
                    if not chunk:
                        return
                    if len(buffers[name]) + len(chunk) > limit:
                        oversized.add(name)
                        kill_process()
                        return
                    buffers[name].extend(chunk)
            finally:
                stream.close()
        assert process.stdout is not None
        assert process.stderr is not None
        readers = [
            threading.Thread(target=collect, args=("stdout", process.stdout)),
            threading.Thread(target=collect, args=("stderr", process.stderr)),
        ]
        for reader in readers:
            reader.start()
        try:
            returncode = process.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired as error:
            kill_process()
            process.wait()
            for reader in readers:
                reader.join()
            raise BookledgerError(
                "calibre_timeout", f"Calibre command exceeded the {self.timeout:g}s timeout."
            ) from error
        for reader in readers:
            reader.join()
        if oversized:
            stream = ", ".join(sorted(oversized))
            raise BookledgerError(
                "calibre_output_too_large",
                f"Calibre command exceeded the configured {stream} output limit.",
            )
        stdout = bytes(buffers["stdout"]).decode("utf-8", errors="replace")
        stderr = bytes(buffers["stderr"]).decode("utf-8", errors="replace")
        if returncode != 0:
            detail = stderr.strip()[:2000]
            message = "Calibre command failed."
            if detail:
                message = f"{message} {detail}"
            raise BookledgerError("calibre_command_failed", message)
        return CommandOutput(stdout, stderr)

    def version(self) -> str:
        return self._run(["--version"]).stdout.strip()

    def read_metadata(self, path: Path) -> dict[str, Any]:
        output = self._run(
            [str(path.resolve())], executable_name=self.ebook_meta_executable
        ).stdout
        return self.parse_ebook_meta(output)

    @staticmethod
    def parse_ebook_meta(output: str) -> dict[str, Any]:
        metadata: dict[str, Any] = {"identifiers": {}}
        for line in output.splitlines():
            key, separator, value = line.partition(":")
            if not separator:
                continue
            field = key.strip().casefold()
            value = value.strip()
            if not value:
                continue
            if field == "title":
                metadata["title"] = value
            elif field in {"author(s)", "authors"}:
                metadata["authors"] = [item.strip() for item in value.split(" & ") if item.strip()]
            elif field in {"language", "languages"}:
                metadata["languages"] = [item.strip() for item in value.split(",") if item.strip()]
            elif field == "publisher":
                metadata["publisher"] = value
            elif field == "series":
                metadata["series"] = value
            elif field in {"series index", "series_index"}:
                try:
                    metadata["series_index"] = float(value)
                except ValueError:
                    continue
            elif field == "isbn":
                metadata["identifiers"]["isbn"] = value
            elif field == "identifiers":
                for item in value.split(","):
                    name, separator, identifier = item.strip().partition(":")
                    if separator and name and identifier:
                        metadata["identifiers"][name.strip()] = identifier.strip()
            elif field == "tags":
                metadata["tags"] = [item.strip() for item in value.split(",") if item.strip()]
        if not metadata["identifiers"]:
            metadata.pop("identifiers")
        return metadata
    def custom_columns(self, library_path: Path) -> dict[str, CustomColumn]:
        output = self._run(["custom_columns", "--details"], library_path).stdout
        lines = output.splitlines()
        entries: list[tuple[int, str]] = []
        for index, line in enumerate(lines):
            value = line.strip().lstrip("#")
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", value):
                entries.append((index, value))

        columns: dict[str, CustomColumn] = {}
        for entry_index, (line_index, label) in enumerate(entries):
            end = entries[entry_index + 1][0] if entry_index + 1 < len(entries) else len(lines)
            raw_details = "\n".join(lines[line_index + 1 : end]).strip()
            try:
                details = ast.literal_eval(raw_details)
            except (SyntaxError, ValueError) as error:
                raise BookledgerError(
                    "calibre_invalid_custom_columns", f"Calibre returned invalid details for custom column {label}."
                ) from error
            if (
                not isinstance(details, dict)
                or details.get("label") != label
                or not isinstance(details.get("name"), str)
                or not isinstance(details.get("datatype"), str)
                or not isinstance(details.get("is_multiple"), bool)
            ):
                raise BookledgerError(
                    "calibre_invalid_custom_columns", f"Calibre returned incomplete details for custom column {label}."
                )
            columns[label] = CustomColumn(
                label=label,
                name=details["name"],
                datatype=details["datatype"],
                is_multiple=details["is_multiple"],
            )
        return columns

    def custom_column_labels(self, library_path: Path) -> set[str]:
        return set(self.custom_columns(library_path))

    def list_records(
        self,
        library_path: Path,
        stable_id_column: str | None = "bl_id",
        extra_columns: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        fields = [
            "title",
            "authors",
            "languages",
            "publisher",
            "identifiers",
            "formats",
            "tags",
            "series",
            "series_index",
        ]
        if stable_id_column or extra_columns:
            labels = self.custom_column_labels(library_path)
            for label in dict.fromkeys((stable_id_column, *extra_columns)):
                if label and label in labels:
                    fields.append(f"*{label}")
        output = self._run(
            ["list", "--fields", ",".join(fields), "--for-machine"],
            library_path,
        ).stdout
        try:
            records = json.loads(output)
        except json.JSONDecodeError as error:
            raise BookledgerError("calibre_invalid_json", "Calibre list --for-machine returned invalid JSON.") from error
        if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
            raise BookledgerError("calibre_invalid_json", "Calibre machine listing was not a JSON array of records.")
        return records

    def add_custom_column(
        self,
        library_path: Path,
        label: str,
        name: str,
        datatype: str,
    ) -> None:
        self._run(["add_custom_column", label, name, datatype], library_path)

    def set_custom(self, library_path: Path, record_id: str, label: str, value: str) -> None:
        self._run(["set_custom", label, record_id, value], library_path)

    def add_book(self, library_path: Path, path: Path, metadata: dict[str, Any]) -> str:
        arguments = ["add", "--duplicates"]
        title = metadata.get("title")
        if isinstance(title, str) and title:
            arguments.extend(["--title", title])
        authors = metadata.get("authors")
        if isinstance(authors, list) and authors:
            arguments.extend(["--authors", " & ".join(str(author) for author in authors)])
        languages = metadata.get("languages")
        if isinstance(languages, list) and languages:
            arguments.extend(["--languages", ",".join(str(language) for language in languages)])
        tags = metadata.get("tags")
        if isinstance(tags, list) and tags:
            arguments.extend(["--tags", ",".join(str(tag) for tag in tags)])
        series = metadata.get("series")
        if isinstance(series, str) and series:
            arguments.extend(["--series", series])
        series_index = metadata.get("series_index")
        if isinstance(series_index, (int, float)):
            arguments.extend(["--series-index", str(series_index)])
        identifiers = metadata.get("identifiers")
        if isinstance(identifiers, dict):
            for name, value in sorted(identifiers.items()):
                if isinstance(name, str) and isinstance(value, str) and value:
                    arguments.extend(["--identifier", f"{name}:{value}"])
        output = self._run([*arguments, str(path)], library_path).stdout
        match = re.search(r"Added book ids:\s*(\d+)(?:\s|,|$)", output)
        if match is None:
            raise BookledgerError("calibre_invalid_add_output", "Calibre did not report the added record ID.")
        return match.group(1)

    def add_format(self, library_path: Path, record_id: str, path: Path) -> None:
        self._run(["add_format", "--dont-replace", record_id, str(path)], library_path)
    def export_format(
        self,
        library_path: Path,
        record_id: str,
        file_format: str,
        output_dir: Path,
    ) -> Path:
        output_dir.mkdir(parents=True, exist_ok=True)
        self._run(
            [
                "export",
                record_id,
                "--to-dir",
                str(output_dir),
                "--formats",
                file_format.upper(),
                "--dont-update-metadata",
                "--dont-write-opf",
                "--dont-save-cover",
                "--dont-save-extra-files",
            ],
            library_path,
        )
        root = output_dir.resolve()
        matches = [
            candidate
            for candidate in output_dir.rglob("*")
            if candidate.is_file()
            and candidate.suffix.casefold() == f".{file_format.casefold()}"
            and candidate.resolve().is_relative_to(root)
        ]
        if len(matches) != 1:
            raise BookledgerError(
                "calibre_export_ambiguous",
                f"Expected one exported {file_format.upper()} for Calibre record {record_id}; found {len(matches)}.",
            )
        return matches[0]
