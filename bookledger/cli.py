from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from bookledger import __version__
from bookledger.artifacts import ArtifactService
from bookledger.backups import BackupService
from bookledger.catalog import CatalogService, EnrollmentService
from bookledger.config import (
    Config,
    Profile,
    add_profile,
    default_database_path,
    load_config,
    rebind_profile,
)
from bookledger.curation import CurationService
from bookledger.errors import BookledgerError, ConfigError
from bookledger.import_plan import ImportPlanService
from bookledger.operations import OperationService
from bookledger.provenance import ProvenanceService
from bookledger.reading import LocatorType, ReadingService, ReadingStatus
from bookledger.storage.db import Database

app = typer.Typer(no_args_is_help=True, help="Local-first catalog and lifecycle tools for digital books.")
profiles_app = typer.Typer(no_args_is_help=True, help="Manage isolated Calibre library profiles.")
app.add_typer(profiles_app, name="profiles")
plan_app = typer.Typer(no_args_is_help=True, help="Inspect immutable import plans.")
app.add_typer(plan_app, name="plan")
sources_app = typer.Typer(no_args_is_help=True, help="Manage acquisition sources.")
collections_app = typer.Typer(no_args_is_help=True, help="Manage source collections.")
acquisitions_app = typer.Typer(no_args_is_help=True, help="Record and inspect acquisitions.")
operations_app = typer.Typer(no_args_is_help=True, help="Inspect and recover journaled operations.")
app.add_typer(sources_app, name="sources")
app.add_typer(collections_app, name="collections")
app.add_typer(acquisitions_app, name="acquisitions")
app.add_typer(operations_app, name="operations")
review_app = typer.Typer(no_args_is_help=True, help="Inspect and decide explicit review items.")
app.add_typer(review_app, name="review")
reading_app = typer.Typer(no_args_is_help=True, help="Manage private local reading progress and event history.")
app.add_typer(reading_app, name="reading")
artifacts_app = typer.Typer(no_args_is_help=True, help="Register and verify derivative file references.")
app.add_typer(artifacts_app, name="artifacts")
console = Console(stderr=True)


@dataclass
class CLIContext:
    config_path: Path | None
    selected_profile: str | None
    json_output: bool
    no_color: bool
    verbose: bool


@app.callback()
def main(
    ctx: typer.Context,
    config: Path | None = typer.Option(None, "--config", help="Use this configuration file."),
    profile: str | None = typer.Option(None, "--profile", help="Select a named library profile."),
    json_output: bool = typer.Option(False, "--json", help="Write a versioned JSON envelope."),
    no_color: bool = typer.Option(False, "--no-color", help="Disable terminal color."),
    verbose: bool = typer.Option(False, "--verbose", help="Show additional diagnostics."),
) -> None:
    ctx.obj = CLIContext(config, profile, json_output, no_color, verbose)
    if no_color:
        console.no_color = True


def cli_context(ctx: typer.Context) -> CLIContext:
    if not isinstance(ctx.obj, CLIContext):
        raise RuntimeError("CLI context was not initialized.")
    return ctx.obj


def load_for(ctx: typer.Context) -> Config:
    current = cli_context(ctx)
    return load_config(current.config_path, current.selected_profile)


def emit(ctx: typer.Context, command: str, data: dict[str, Any], warnings: tuple[str, ...] = ()) -> None:
    current = cli_context(ctx)
    if current.json_output:
        typer.echo(json.dumps({"schema_version": 1, "command": command, "data": data, "warnings": warnings}, ensure_ascii=False))
        return
    typer.echo(f"{command}: {data}")
    for warning in warnings:
        typer.echo(f"Warning: {warning}", err=True)


def fail(ctx: typer.Context, command: str, error: BookledgerError) -> None:
    current = cli_context(ctx)
    if current.json_output:
        typer.echo(
            json.dumps(
                {"schema_version": 1, "command": command, "error": {"code": error.code, "message": error.message}},
                ensure_ascii=False,
            )
        )
    else:
        typer.echo(f"{error.code}: {error.message}", err=True)
    raise typer.Exit(error.exit_code)


def ensure_profile_name(name: str) -> str:
    if not name or any(character in name for character in "./\\[]"):
        raise ConfigError(f"Invalid profile name: {name!r}.")
    return name


def save_library_binding(profile: Profile) -> Database:
    database = Database(default_database_path())
    database.initialize()
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO libraries(id, profile_name, backend, location) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(profile_name) DO UPDATE SET "
            "id=excluded.id, backend=excluded.backend, location=excluded.location",
            (str(profile.id), profile.name, profile.backend, str(profile.library_path)),
        )
    return database

@app.command()
def version(ctx: typer.Context) -> None:
    emit(ctx, "version", {"version": __version__})


@app.command()
def init(
    ctx: typer.Context,
    library: Path = typer.Option(..., "--library", help="Existing Calibre library directory."),
    name: str = typer.Option("personal", "--name", help="Name for the new profile."),
) -> None:
    try:
        config = load_for(ctx)
        updated = add_profile(config, ensure_profile_name(name), library, activate=True)
        profile = updated.profiles[name]
        database = save_library_binding(profile)
        emit(
            ctx,
            "init",
            {
                "profile": name,
                "profile_id": str(profile.id),
                "config": str(updated.path),
                "database": str(database.path),
            },
        )
    except BookledgerError as error:
        fail(ctx, "init", error)

@app.command()
def doctor(ctx: typer.Context) -> None:
    warnings: list[str] = []
    checks: list[dict[str, str]] = []
    try:
        config = load_for(ctx)
        database = Database(default_database_path())
        database_health = database.health()
    except BookledgerError as error:
        fail(ctx, "doctor", error)
    except sqlite3.Error as error:
        fail(ctx, "doctor", BookledgerError("database_error", f"Cannot inspect local database: {error}"))

    profile = config.profile
    if profile is None:
        warnings.append("No profile is configured. Run bookledger init --library PATH.")
        checks.append({"name": "profile", "status": "warn", "message": "No active profile."})
    else:
        checks.append({"name": "profile", "status": "ok", "message": profile.name})
        executable = shutil.which(profile.calibredb)
        if executable is None:
            warnings.append(
                f"Calibre CLI not found: {profile.calibredb}. Catalog-only operations remain available."
            )
            checks.append({"name": "calibredb", "status": "warn", "message": "Not found."})
        else:
            try:
                result = subprocess.run(
                    [executable, "--version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=5,
                    check=True,
                )
                checks.append({"name": "calibredb", "status": "ok", "message": result.stdout.strip()})
            except (OSError, subprocess.SubprocessError) as error:
                warnings.append(f"Could not query Calibre version: {error}")
                checks.append({"name": "calibredb", "status": "warn", "message": str(error)})
        if profile.library_path.is_dir():
            calibre_database = profile.library_path / "metadata.db"
            if not calibre_database.is_file():
                warnings.append(
                    "Calibre metadata.db is missing; read-only probes were skipped to avoid initializing the library."
                )
                checks.append(
                    {"name": "library_path", "status": "warn", "message": "Calibre metadata.db is missing."}
                )
            else:
                checks.append(
                    {"name": "library_path", "status": "ok", "message": "Calibre library is accessible."}
                )
                if executable is not None:
                    for check_name, arguments in (
                        ("library_access", ["list", "--for-machine", "--limit", "1"]),
                        ("custom_columns", ["custom_columns", "--details"]),
                    ):
                        try:
                            subprocess.run(
                                [executable, "--with-library", str(profile.library_path), *arguments],
                                capture_output=True,
                                text=True,
                                encoding="utf-8",
                                timeout=15,
                                check=True,
                            )
                            checks.append(
                                {"name": check_name, "status": "ok", "message": "Read-only check passed."}
                            )
                        except (OSError, subprocess.SubprocessError) as error:
                            warnings.append(f"Calibre {check_name} check failed: {error}")
                            checks.append(
                                {"name": check_name, "status": "warn", "message": "Read-only check failed."}
                            )
        else:
            warnings.append(f"Configured library is unavailable: {profile.library_path}")
            checks.append({"name": "library_path", "status": "warn", "message": "Path is not a directory."})

    if database_health["exists"]:
        healthy = database_health["integrity"] == "ok" and database_health["schema_current"] is True
        checks.append(
            {"name": "database", "status": "ok" if healthy else "fail", "message": str(database_health)}
        )
        if not healthy:
            warnings.append("Local database integrity or schema check failed.")
        if database_health["pending_operations"]:
            warnings.append(f"{database_health['pending_operations']} operation(s) need recovery.")
    else:
        warnings.append("Local database is not initialized. Run bookledger init.")
        checks.append({"name": "database", "status": "warn", "message": "Not initialized."})

    backup_parent = database.path.parent
    backup_ready = backup_parent.is_dir() and os.access(backup_parent, os.W_OK)
    checks.append(
        {"name": "backup_directory", "status": "ok" if backup_ready else "warn", "message": "Writable." if backup_ready else "Not yet writable."}
    )
    if not backup_ready:
        warnings.append("The local data directory is not writable for future database backups.")
    data = {"status": "degraded" if warnings else "healthy", "checks": checks, "database": database_health}
    emit(ctx, "doctor", data, tuple(warnings))



@app.command("backup")
def backup_command(
    ctx: typer.Context,
    target: Path = typer.Argument(..., help="New directory for the Bookledger backup bundle."),
) -> None:
    try:
        result = BackupService(Database(default_database_path()), load_for(ctx)).backup(target)
        emit(ctx, "backup", result)
    except BookledgerError as error:
        fail(ctx, "backup", error)
    except (OSError, sqlite3.Error) as error:
        fail(ctx, "backup", BookledgerError("backup_error", f"Cannot create backup: {error}", 4))


@app.command("restore-check")
def restore_check_command(
    ctx: typer.Context,
    target: Path = typer.Argument(..., help="Backup bundle directory to inspect without restoring."),
) -> None:
    try:
        result = BackupService(Database(default_database_path()), load_for(ctx)).restore_check(target)
        emit(ctx, "restore-check", result, tuple(result["warnings"]))
        if result["status"] != "compatible":
            raise typer.Exit(4)
    except BookledgerError as error:
        fail(ctx, "restore-check", error)
    except (OSError, sqlite3.Error) as error:
        fail(ctx, "restore-check", BookledgerError("backup_error", f"Cannot inspect backup: {error}", 4))


def catalog_for(ctx: typer.Context) -> CatalogService:
    config = load_for(ctx)
    if config.profile is None:
        raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
    return CatalogService(Database(default_database_path()), config.profile)

def curation_for(ctx: typer.Context) -> CurationService:
    config = load_for(ctx)
    if config.profile is None:
        raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
    return CurationService(Database(default_database_path()), config.profile)

def reading_for(ctx: typer.Context) -> ReadingService:
    config = load_for(ctx)
    if config.profile is None:
        raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
    return ReadingService(Database(default_database_path()), config.profile.name)


def artifacts_for(ctx: typer.Context) -> ArtifactService:
    config = load_for(ctx)
    if config.profile is None:
        raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
    return ArtifactService(Database(default_database_path()), config.profile)




@app.command()
def scan(ctx: typer.Context) -> None:
    try:
        result = catalog_for(ctx).scan()
        emit(ctx, "scan", result, tuple(result["warnings"]))
    except BookledgerError as error:
        fail(ctx, "scan", error)
    except sqlite3.Error as error:
        fail(ctx, "scan", BookledgerError("database_error", f"Cannot update local catalog: {error}"))



@app.command()
def enroll(
    ctx: typer.Context,
    apply_changes: bool = typer.Option(False, "--apply", help="Write the stable UUID column and record mirrors."),
    recover_operation: str | None = typer.Option(None, "--recover", help="Reconcile a journaled enrollment operation."),
) -> None:
    try:
        if apply_changes and recover_operation is not None:
            raise ConfigError("Use either --apply or --recover, not both.")
        catalog = catalog_for(ctx)
        service = EnrollmentService(catalog.database, catalog.profile, catalog.calibre)
        if recover_operation is not None:
            result = service.recover(recover_operation)
        elif apply_changes:
            result = service.apply()
        else:
            result = service.plan()
        emit(ctx, "enroll", result)
    except BookledgerError as error:
        fail(ctx, "enroll", error)
    except sqlite3.Error as error:
        fail(ctx, "enroll", BookledgerError("database_error", f"Cannot journal enrollment: {error}"))

@app.command("import")
def import_path(
    ctx: typer.Context,
    path: Path = typer.Argument(..., help="File or directory to inspect without moving or modifying it."),
    source: str | None = typer.Option(None, "--source", help="Stable acquisition source slug."),
    collection: str | None = typer.Option(None, "--collection", help="Source collection or bundle name."),
    ownership: str | None = typer.Option(None, "--ownership", help="User-supplied ownership classification."),
    kind: str | None = typer.Option(None, "--kind", help="User-supplied edition classification."),
    reference: str | None = typer.Option(None, "--reference", help="Stable external purchase or batch reference."),
) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        service = ImportPlanService(Database(default_database_path()), config.profile)
        result = service.create(path, source, collection, ownership, kind, reference)
        emit(ctx, "import", result)
    except BookledgerError as error:
        fail(ctx, "import", error)
    except sqlite3.Error as error:
        fail(ctx, "import", BookledgerError("database_error", f"Cannot save import plan: {error}"))


@plan_app.command("show")
def plan_show(
    ctx: typer.Context,
    identifier: str = typer.Argument(..., help="Import plan UUID or prefix."),
) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        service = ImportPlanService(Database(default_database_path()), config.profile)
        emit(ctx, "plan show", service.show(identifier))
    except BookledgerError as error:
        fail(ctx, "plan show", error)
    except sqlite3.Error as error:
        fail(ctx, "plan show", BookledgerError("database_error", f"Cannot read import plan: {error}"))
@plan_app.command("apply")
def plan_apply(
    ctx: typer.Context,
    identifier: str = typer.Argument(..., help="Import plan UUID or prefix."),
    confirm_group: list[str] | None = typer.Option(
        None,
        "--confirm-group",
        help="Explicitly treat a review-only file group as one new edition. Repeat for multiple groups.",
    ),
) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        service = ImportPlanService(Database(default_database_path()), config.profile)
        emit(ctx, "plan apply", service.apply(identifier, confirm_group or []))
    except BookledgerError as error:
        fail(ctx, "plan apply", error)
    except sqlite3.Error as error:
        fail(ctx, "plan apply", BookledgerError("database_error", f"Cannot apply import plan: {error}"))



@sources_app.command("add")
def source_add(
    ctx: typer.Context,
    slug: str = typer.Argument(..., help="Stable canonical source slug."),
    name: str = typer.Option(..., "--name", help="Human-readable source name."),
    url: str | None = typer.Option(None, "--url"),
) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        result = ProvenanceService(Database(default_database_path()), config.profile).add_source(slug, name, url)
        emit(ctx, "sources add", result)
    except BookledgerError as error:
        fail(ctx, "sources add", error)
    except sqlite3.Error as error:
        fail(ctx, "sources add", BookledgerError("database_error", f"Cannot save source: {error}"))


@sources_app.command("list")
def sources_list(ctx: typer.Context) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        emit(ctx, "sources list", {"items": ProvenanceService(Database(default_database_path()), config.profile).list_sources()})
    except BookledgerError as error:
        fail(ctx, "sources list", error)
    except sqlite3.Error as error:
        fail(ctx, "sources list", BookledgerError("database_error", f"Cannot read sources: {error}"))


@collections_app.command("add")
def collection_add(
    ctx: typer.Context,
    source: str = typer.Argument(..., help="Canonical source slug."),
    name: str = typer.Argument(..., help="Collection or bundle name."),
    reference: str | None = typer.Option(None, "--reference"),
    acquired_at: str | None = typer.Option(None, "--acquired-at"),
) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        result = ProvenanceService(Database(default_database_path()), config.profile).add_collection(
            source, name, reference, acquired_at
        )
        emit(ctx, "collections add", result)
    except BookledgerError as error:
        fail(ctx, "collections add", error)
    except sqlite3.Error as error:
        fail(ctx, "collections add", BookledgerError("database_error", f"Cannot save collection: {error}"))


@collections_app.command("list")
def collections_list(
    ctx: typer.Context,
    source: str | None = typer.Option(None, "--source", help="Filter by canonical source slug."),
) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        result = ProvenanceService(Database(default_database_path()), config.profile).list_collections(source)
        emit(ctx, "collections list", {"items": result})
    except BookledgerError as error:
        fail(ctx, "collections list", error)
    except sqlite3.Error as error:
        fail(ctx, "collections list", BookledgerError("database_error", f"Cannot read collections: {error}"))


@collections_app.command("show")
def collection_show(ctx: typer.Context, identifier: str = typer.Argument(..., help="Collection UUID or prefix.")) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        result = ProvenanceService(Database(default_database_path()), config.profile).show_collection(identifier)
        emit(ctx, "collections show", result)
    except BookledgerError as error:
        fail(ctx, "collections show", error)
    except sqlite3.Error as error:
        fail(ctx, "collections show", BookledgerError("database_error", f"Cannot read collection: {error}"))


@acquisitions_app.command("add")
def acquisition_add(
    ctx: typer.Context,
    edition_id: str = typer.Argument(..., help="Edition UUID."),
    source: str = typer.Option(..., "--source", help="Canonical source slug."),
    ownership: str = typer.Option(..., "--ownership", help="User-supplied ownership kind."),
    collection: str | None = typer.Option(None, "--collection"),
    acquired_at: str | None = typer.Option(None, "--acquired-at"),
    expires_at: str | None = typer.Option(None, "--expires-at"),
    reference: str | None = typer.Option(None, "--reference", help="Stable external purchase reference."),
    filename: str | None = typer.Option(None, "--filename"),
    notes: str | None = typer.Option(None, "--notes"),
    file_format: list[str] | None = typer.Option(None, "--format", help="Limit linked representations. Repeat as needed."),
) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        result = ProvenanceService(Database(default_database_path()), config.profile).add_acquisition(
            edition_id,
            source,
            ownership,
            collection,
            acquired_at,
            expires_at,
            reference,
            filename,
            notes,
            file_format or [],
        )
        emit(ctx, "acquisitions add", result)
    except BookledgerError as error:
        fail(ctx, "acquisitions add", error)
    except sqlite3.Error as error:
        fail(ctx, "acquisitions add", BookledgerError("database_error", f"Cannot save acquisition: {error}"))


@acquisitions_app.command("list")
def acquisitions_list(
    ctx: typer.Context,
    edition_id: str | None = typer.Option(None, "--edition", help="Filter by edition UUID."),
) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        result = ProvenanceService(Database(default_database_path()), config.profile).list_acquisitions(edition_id)
        emit(ctx, "acquisitions list", {"items": result})
    except BookledgerError as error:
        fail(ctx, "acquisitions list", error)
    except sqlite3.Error as error:
        fail(ctx, "acquisitions list", BookledgerError("database_error", f"Cannot read acquisitions: {error}"))


@operations_app.command("list")
def operations_list(
    ctx: typer.Context,
    limit: int = typer.Option(50, "--limit", min=1, max=100),
) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        result = OperationService(Database(default_database_path()), config.profile).list(limit)
        emit(ctx, "operations list", {"items": result})
    except BookledgerError as error:
        fail(ctx, "operations list", error)
    except sqlite3.Error as error:
        fail(ctx, "operations list", BookledgerError("database_error", f"Cannot read operations: {error}"))


@operations_app.command("show")
def operation_show(ctx: typer.Context, identifier: str = typer.Argument(..., help="Operation UUID or prefix.")) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        result = OperationService(Database(default_database_path()), config.profile).show(identifier)
        emit(ctx, "operations show", result)
    except BookledgerError as error:
        fail(ctx, "operations show", error)
    except sqlite3.Error as error:
        fail(ctx, "operations show", BookledgerError("database_error", f"Cannot read operation: {error}"))


@operations_app.command("recover")
def operation_recover(ctx: typer.Context, identifier: str = typer.Argument(..., help="Operation UUID.")) -> None:
    try:
        config = load_for(ctx)
        if config.profile is None:
            raise ConfigError("No library profile is configured. Run bookledger init --library PATH.")
        result = OperationService(Database(default_database_path()), config.profile).recover(identifier)
        emit(ctx, "operations recover", result)
    except BookledgerError as error:
        fail(ctx, "operations recover", error)
    except sqlite3.Error as error:
        fail(ctx, "operations recover", BookledgerError("database_error", f"Cannot recover operation: {error}"))



@app.command()
def classify(
    ctx: typer.Context,
    identifier: str | None = typer.Argument(None, help="Optional edition UUID or prefix."),
    proposals: Path | None = typer.Option(None, "--proposals", help="Validated versioned JSON proposal file."),
) -> None:
    try:
        result = curation_for(ctx).classify(identifier, proposals)
        emit(ctx, "classify", result)
    except BookledgerError as error:
        fail(ctx, "classify", error)
    except sqlite3.Error as error:
        fail(ctx, "classify", BookledgerError("database_error", f"Cannot save classification reviews: {error}"))


@app.command()
def duplicates(
    ctx: typer.Context,
    limit: int = typer.Option(1000, min=1, max=5000, help="Maximum findings to return."),
) -> None:
    try:
        result = curation_for(ctx).duplicates(limit)
        warnings = tuple(result.pop("warnings"))
        emit(ctx, "duplicates", result, warnings)
    except BookledgerError as error:
        fail(ctx, "duplicates", error)
    except sqlite3.Error as error:
        fail(ctx, "duplicates", BookledgerError("database_error", f"Cannot read duplicate candidates: {error}"))


@review_app.command("list")
def review_list(
    ctx: typer.Context,
    status: str = typer.Option("pending", help="pending, accepted, rejected, or all."),
    limit: int = typer.Option(100, min=1, max=1000),
    offset: int = typer.Option(0, min=0),
) -> None:
    try:
        emit(ctx, "review list", curation_for(ctx).review_list(status, limit, offset))
    except BookledgerError as error:
        fail(ctx, "review list", error)
    except sqlite3.Error as error:
        fail(ctx, "review list", BookledgerError("database_error", f"Cannot read reviews: {error}"))


@review_app.command("show")
def review_show(ctx: typer.Context, identifier: str = typer.Argument(..., help="Review UUID or prefix.")) -> None:
    try:
        emit(ctx, "review show", curation_for(ctx).review_show(identifier))
    except BookledgerError as error:
        fail(ctx, "review show", error)
    except sqlite3.Error as error:
        fail(ctx, "review show", BookledgerError("database_error", f"Cannot read review: {error}"))


@review_app.command("accept")
def review_accept(ctx: typer.Context, identifier: str = typer.Argument(..., help="Review UUID or prefix.")) -> None:
    try:
        emit(ctx, "review accept", curation_for(ctx).decide_review(identifier, "accept"))
    except BookledgerError as error:
        fail(ctx, "review accept", error)
    except sqlite3.Error as error:
        fail(ctx, "review accept", BookledgerError("database_error", f"Cannot accept review: {error}"))


@review_app.command("reject")
def review_reject(ctx: typer.Context, identifier: str = typer.Argument(..., help="Review UUID or prefix.")) -> None:
    try:
        emit(ctx, "review reject", curation_for(ctx).decide_review(identifier, "reject"))
    except BookledgerError as error:
        fail(ctx, "review reject", error)
    except sqlite3.Error as error:
        fail(ctx, "review reject", BookledgerError("database_error", f"Cannot reject review: {error}"))


@app.command()
def audit(ctx: typer.Context) -> None:
    try:
        emit(ctx, "audit", curation_for(ctx).audit())
    except BookledgerError as error:
        fail(ctx, "audit", error)
    except sqlite3.Error as error:
        fail(ctx, "audit", BookledgerError("database_error", f"Cannot read audit findings: {error}"))


@app.command()
def stats(ctx: typer.Context) -> None:
    try:
        emit(ctx, "stats", curation_for(ctx).stats())
    except BookledgerError as error:
        fail(ctx, "stats", error)
    except sqlite3.Error as error:
        fail(ctx, "stats", BookledgerError("database_error", f"Cannot calculate statistics: {error}"))


@reading_app.command("set")
def reading_set(
    ctx: typer.Context,
    representation_id: str = typer.Argument(..., help="Representation UUID or prefix."),
    locator_type: LocatorType = typer.Argument(..., help="koreader-xpointer, epub-cfi, page, audio-ms, or fraction."),
    locator_value: str = typer.Argument(..., help="Opaque locator value."),
    status: ReadingStatus = typer.Option(..., "--status", help="unread, reading, finished, or paused."),
    user: str = typer.Option("default", "--user", help="Private local user key."),
    fraction: float | None = typer.Option(None, min=0, max=1),
    expected_revision: int | None = typer.Option(None, min=0),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key"),
    observed_at: str | None = typer.Option(None, "--observed-at"),
    device: str | None = typer.Option(None, "--device"),
) -> None:
    try:
        result = reading_for(ctx).set(
            representation_id,
            locator_type,
            locator_value,
            status,
            user_key=user,
            fraction=fraction,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            observed_at=observed_at,
            device=device,
        )
        emit(ctx, "reading set", result)
    except BookledgerError as error:
        fail(ctx, "reading set", error)
    except sqlite3.Error as error:
        fail(ctx, "reading set", BookledgerError("database_error", f"Cannot save reading progress: {error}"))


@reading_app.command("show")
def reading_show(
    ctx: typer.Context,
    representation_id: str = typer.Argument(..., help="Representation UUID or prefix."),
    user: str = typer.Option("default", "--user", help="Private local user key."),
) -> None:
    try:
        emit(ctx, "reading show", reading_for(ctx).show(representation_id, user))
    except BookledgerError as error:
        fail(ctx, "reading show", error)
    except sqlite3.Error as error:
        fail(ctx, "reading show", BookledgerError("database_error", f"Cannot read progress: {error}"))


@reading_app.command("list")
def reading_list(
    ctx: typer.Context,
    user: str = typer.Option("default", "--user", help="Private local user key."),
    limit: int = typer.Option(100, min=1, max=1000),
    offset: int = typer.Option(0, min=0),
) -> None:
    try:
        emit(ctx, "reading list", reading_for(ctx).list(user, limit, offset))
    except BookledgerError as error:
        fail(ctx, "reading list", error)
    except sqlite3.Error as error:
        fail(ctx, "reading list", BookledgerError("database_error", f"Cannot list reading progress: {error}"))


@reading_app.command("history")
def reading_history(
    ctx: typer.Context,
    representation_id: str = typer.Argument(..., help="Representation UUID or prefix."),
    user: str = typer.Option("default", "--user", help="Private local user key."),
    limit: int = typer.Option(100, min=1, max=1000),
    offset: int = typer.Option(0, min=0),
) -> None:
    try:
        emit(ctx, "reading history", reading_for(ctx).history(representation_id, user, limit, offset))
    except BookledgerError as error:
        fail(ctx, "reading history", error)
    except sqlite3.Error as error:
        fail(ctx, "reading history", BookledgerError("database_error", f"Cannot read event history: {error}"))


@reading_app.command("reset")
def reading_reset(
    ctx: typer.Context,
    representation_id: str = typer.Argument(..., help="Representation UUID or prefix."),
    expected_revision: int = typer.Option(..., "--expected-revision", min=0),
    confirm: bool = typer.Option(False, "--confirm", help="Confirm resetting current progress."),
    user: str = typer.Option("default", "--user", help="Private local user key."),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key"),
    observed_at: str | None = typer.Option(None, "--observed-at"),
    device: str | None = typer.Option(None, "--device"),
) -> None:
    try:
        result = reading_for(ctx).reset(
            representation_id,
            user_key=user,
            expected_revision=expected_revision,
            confirmed=confirm,
            idempotency_key=idempotency_key,
            observed_at=observed_at,
            device=device,
        )
        emit(ctx, "reading reset", result)
    except BookledgerError as error:
        fail(ctx, "reading reset", error)
    except sqlite3.Error as error:
        fail(ctx, "reading reset", BookledgerError("database_error", f"Cannot reset reading progress: {error}"))


@artifacts_app.command("register")
def artifacts_register(
    ctx: typer.Context,
    edition_id: str = typer.Argument(..., help="Edition UUID."),
    source_representation_id: str = typer.Option(..., "--source-representation", help="Source representation UUID."),
    source_sha256: str = typer.Option(..., "--source-sha256", help="SHA-256 recorded for the source representation."),
    artifact_type: str = typer.Option(..., "--type", help="Derivative type, for example audiobook."),
    producer: str = typer.Option(..., "--producer", help="Producer name, for example ttsforge."),
    uri: str = typer.Option(..., "--uri", help="Local artifact path or file: URI."),
    producer_version: str | None = typer.Option(None, "--producer-version"),
    file_format: str | None = typer.Option(None, "--format"),
    language: str | None = typer.Option(None, "--language"),
    voice: str | None = typer.Option(None, "--voice"),
    alignment_manifest: Path | None = typer.Option(None, "--alignment-manifest", help="Optional local alignment manifest."),
) -> None:
    try:
        result = artifacts_for(ctx).register(
            edition_id,
            source_representation_id,
            source_sha256,
            artifact_type,
            producer,
            uri,
            producer_version=producer_version,
            file_format=file_format,
            language=language,
            voice=voice,
            alignment_manifest=alignment_manifest,
        )
        emit(ctx, "artifacts register", result.model_dump(mode="json"))
    except BookledgerError as error:
        fail(ctx, "artifacts register", error)
    except sqlite3.Error as error:
        fail(ctx, "artifacts register", BookledgerError("database_error", f"Cannot register artifact: {error}"))


@artifacts_app.command("list")
def artifacts_list(
    ctx: typer.Context,
    edition_id: str | None = typer.Argument(None, help="Optional edition UUID filter."),
) -> None:
    try:
        items = artifacts_for(ctx).list(edition_id)
        emit(ctx, "artifacts list", {"items": [item.model_dump(mode="json") for item in items]})
    except BookledgerError as error:
        fail(ctx, "artifacts list", error)
    except sqlite3.Error as error:
        fail(ctx, "artifacts list", BookledgerError("database_error", f"Cannot list artifacts: {error}"))


@artifacts_app.command("verify")
def artifacts_verify(
    ctx: typer.Context,
    artifact_id: str = typer.Argument(..., help="Artifact UUID or prefix."),
) -> None:
    try:
        result = artifacts_for(ctx).verify(artifact_id)
        emit(ctx, "artifacts verify", result.model_dump(mode="json"))
    except BookledgerError as error:
        fail(ctx, "artifacts verify", error)
    except sqlite3.Error as error:
        fail(ctx, "artifacts verify", BookledgerError("database_error", f"Cannot verify artifact: {error}"))


@app.command()
def search(
    ctx: typer.Context,
    query: str | None = typer.Option(None, "--query", help="Search title and author text."),
    language: str | None = typer.Option(None, "--language"),
    file_format: str | None = typer.Option(None, "--format"),
    kind: str | None = typer.Option(None, "--kind"),
    source: str | None = typer.Option(None, "--source"),
    collection: str | None = typer.Option(None, "--collection"),
    ownership: str | None = typer.Option(None, "--ownership"),
    tag: str | None = typer.Option(None, "--tag"),
    status: str | None = typer.Option(None, "--status"),
    artifact: str | None = typer.Option(None, "--artifact", help="Filter by available or unavailable derivative."),
    limit: int = typer.Option(50, min=1, max=1000),
    offset: int = typer.Option(0, min=0),
) -> None:
    try:
        if artifact not in (None, "available", "unavailable"):
            raise ConfigError("--artifact must be 'available' or 'unavailable'.")
        result = catalog_for(ctx).search(
            query=query,
            language=language,
            file_format=file_format,
            kind=kind,
            source=source,
            collection=collection,
            ownership=ownership,
            tag=tag,
            status=status,
            artifact_available=None if artifact is None else artifact == "available",
            limit=limit,
            offset=offset,
        )
        emit(ctx, "search", result)
    except BookledgerError as error:
        fail(ctx, "search", error)
    except sqlite3.Error as error:
        fail(ctx, "search", BookledgerError("database_error", f"Cannot read local catalog: {error}"))


@app.command()
def show(ctx: typer.Context, identifier: str = typer.Argument(..., help="Edition UUID or prefix.")) -> None:
    try:
        emit(ctx, "show", catalog_for(ctx).show(identifier))
    except BookledgerError as error:
        fail(ctx, "show", error)
    except sqlite3.Error as error:
        fail(ctx, "show", BookledgerError("database_error", f"Cannot read local catalog: {error}"))


@app.command()
def resolve(
    ctx: typer.Context,
    identifier: str = typer.Argument(..., help="Edition UUID or prefix."),
    file_format: str = typer.Option(..., "--format", help="Requested format: epub, pdf, mobi, or cbz."),
    output_dir: Path | None = typer.Option(None, "--output-dir", help="Private export directory."),
    allow_fallback: bool = typer.Option(False, "--allow-fallback", help="Allow a configured preferred format."),
) -> None:
    try:
        result = catalog_for(ctx).resolve(identifier, file_format, output_dir, allow_fallback)
        emit(ctx, "resolve", result)
    except BookledgerError as error:
        fail(ctx, "resolve", error)
    except sqlite3.Error as error:
        fail(ctx, "resolve", BookledgerError("database_error", f"Cannot resolve from local catalog: {error}"))
@profiles_app.command("list")
def list_profiles(ctx: typer.Context) -> None:
    try:
        config = load_for(ctx)
    except BookledgerError as error:
        fail(ctx, "profiles list", error)
    values = [
        {
            "name": profile.name,
            "id": str(profile.id),
            "backend": profile.backend,
            "library_path": str(profile.library_path),
            "active": profile.name == config.active_profile,
        }
        for profile in sorted(config.profiles.values(), key=lambda item: item.name)
    ]
    emit(ctx, "profiles list", {"profiles": values})


@profiles_app.command("add")
def add_profile_command(
    ctx: typer.Context,
    name: str = typer.Argument(...),
    library: Path = typer.Option(..., "--library", help="Existing Calibre library directory."),
    calibredb: str = typer.Option("calibredb", "--calibredb", help="Calibre CLI executable."),
    activate: bool = typer.Option(False, "--activate", help="Make this the active profile."),
) -> None:
    try:
        config = load_for(ctx)
        result = add_profile(config, ensure_profile_name(name), library, calibredb, activate)
        profile = result.profiles[name]
        save_library_binding(profile)
        emit(
            ctx,
            "profiles add",
            {"name": name, "id": str(profile.id), "active": result.active_profile == name},
        )
    except BookledgerError as error:
        fail(ctx, "profiles add", error)


@profiles_app.command("rebind")
def rebind_profile_command(
    ctx: typer.Context,
    name: str = typer.Argument(...),
    library: Path = typer.Option(..., "--library", help="New existing Calibre library directory."),
) -> None:
    try:
        config = load_for(ctx)
        result = rebind_profile(config, name, library)
        profile = result.profiles[name]
        save_library_binding(profile)
        emit(
            ctx,
            "profiles rebind",
            {"name": name, "id": str(profile.id), "library_path": str(profile.library_path)},
        )
    except BookledgerError as error:
        fail(ctx, "profiles rebind", error)


if __name__ == "__main__":
    app()
