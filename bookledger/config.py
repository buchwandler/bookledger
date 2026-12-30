from __future__ import annotations

import json
import os
import tempfile
import tomllib
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

from platformdirs import user_config_dir, user_data_dir

from bookledger.errors import ConfigError, NotFoundError

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class ClassificationConfig:
    languages: tuple[str, ...] = ("eng", "deu")
    kinds: tuple[str, ...] = ("fiction", "textbook", "nonfiction", "comic", "manga", "other")
    kind_aliases: dict[str, str] = field(default_factory=dict)
    language_aliases: dict[str, str] = field(default_factory=dict)


def _classification_config(value: object) -> ClassificationConfig:
    if not isinstance(value, dict):
        raise TypeError("classification must be a table")
    languages = value.get("languages", ("eng", "deu"))
    kinds = value.get("kinds", ("fiction", "textbook", "nonfiction", "comic", "manga", "other"))
    kind_aliases = value.get("kind_aliases", {})
    language_aliases = value.get("language_aliases", {})
    if not isinstance(languages, list | tuple) or not all(isinstance(item, str) and item.strip() for item in languages):
        raise TypeError("classification languages must be non-empty strings")
    if not isinstance(kinds, list | tuple) or not all(isinstance(item, str) and item.strip() for item in kinds):
        raise TypeError("classification kinds must be non-empty strings")
    if not languages or len({item.casefold() for item in languages}) != len(languages):
        raise TypeError("classification languages must be non-empty and unique")
    if not kinds or len({item.casefold() for item in kinds}) != len(kinds):
        raise TypeError("classification kinds must be non-empty and unique")
    if not isinstance(kind_aliases, dict) or not all(
        isinstance(key, str) and key.strip() and isinstance(item, str) and item.strip()
        for key, item in kind_aliases.items()
    ):
        raise TypeError("classification kind_aliases must map non-empty strings to strings")
    if not isinstance(language_aliases, dict) or not all(
        isinstance(key, str) and key.strip() and isinstance(item, str) and item.strip()
        for key, item in language_aliases.items()
    ):
        raise TypeError("classification language_aliases must map non-empty strings to strings")
    kind_targets = {item.casefold() for item in kinds}
    language_targets = {item.casefold() for item in languages}
    if any(item.casefold() not in kind_targets for item in kind_aliases.values()):
        raise TypeError("classification kind_aliases must target configured kinds")
    if any(item.casefold() not in language_targets for item in language_aliases.values()):
        raise TypeError("classification language_aliases must target configured languages")
    return ClassificationConfig(
        tuple(item.strip() for item in languages),
        tuple(item.strip() for item in kinds),
        {key.strip(): item.strip() for key, item in kind_aliases.items()},
        {key.strip(): item.strip() for key, item in language_aliases.items()},
    )

def normalize_classification_kind(value: str, taxonomy: ClassificationConfig) -> str:
    normalized = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    kinds = {" ".join(unicodedata.normalize("NFKC", item).casefold().split()): item for item in taxonomy.kinds}
    aliases = {
        " ".join(unicodedata.normalize("NFKC", key).casefold().split()): target
        for key, target in taxonomy.kind_aliases.items()
    }
    canonical = kinds.get(aliases.get(normalized, normalized))
    if canonical is None:
        raise ConfigError(f"Unknown classification kind {value!r}.")
    return canonical


@dataclass(frozen=True)
class Profile:
    name: str
    id: UUID
    backend: str
    library_path: Path
    calibredb: str = "calibredb"
    preferred_formats: tuple[str, ...] = ("epub", "pdf", "mobi", "cbz")
    stable_id_column: str = "bl_id"
    classification: ClassificationConfig = field(default_factory=ClassificationConfig)


@dataclass(frozen=True)
class Config:
    path: Path
    active_profile: str | None
    profiles: dict[str, Profile]
    selected_profile: str | None

    @property
    def profile(self) -> Profile | None:
        if self.selected_profile is None:
            return None
        return self.profiles[self.selected_profile]


def default_config_path() -> Path:
    return Path(user_config_dir("bookledger")) / "config.toml"


def default_database_path() -> Path:
    configured = os.environ.get("BOOKLEDGER_DATABASE")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(user_data_dir("bookledger")) / "bookledger.sqlite3"


def resolve_config_path(explicit: Path | None = None) -> Path:
    value = explicit or os.environ.get("BOOKLEDGER_CONFIG")
    return Path(value).expanduser().resolve() if value else default_config_path()


def load_config(
    explicit_path: Path | None = None,
    selected_profile: str | None = None,
    environ: dict[str, str] | None = None,
) -> Config:
    env = os.environ if environ is None else environ
    config_path = resolve_config_path(explicit_path or (Path(env["BOOKLEDGER_CONFIG"]) if "BOOKLEDGER_CONFIG" in env else None))
    if not config_path.exists():
        return Config(config_path, None, {}, None)
    try:
        with config_path.open("rb") as stream:
            document = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"Cannot read config {config_path}: {error}") from error
    if document.get("schema_version") != SCHEMA_VERSION:
        raise ConfigError(
            f"Unsupported config schema_version {document.get('schema_version')!r}; expected {SCHEMA_VERSION}."
        )

    profiles: dict[str, Profile] = {}
    for name, value in document.get("profiles", {}).items():
        try:
            library_path = Path(value["library_path"]).expanduser()
            if not library_path.is_absolute():
                library_path = config_path.parent / library_path
            profiles[name] = Profile(
                name=name,
                id=UUID(value["id"]),
                backend=value.get("backend", "calibre"),
                library_path=library_path.resolve(),
                calibredb=value.get("calibredb", "calibredb"),
                preferred_formats=tuple(value.get("preferred_formats", ("epub", "pdf", "mobi", "cbz"))),
                stable_id_column=value.get("stable_id_column", "bl_id"),
                classification=_classification_config(value.get("classification", {})),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ConfigError(f"Invalid profile {name!r} in {config_path}: {error}") from error

    active = document.get("active_profile")
    selected = selected_profile or env.get("BOOKLEDGER_PROFILE") or active
    if selected is not None and selected not in profiles:
        raise NotFoundError(f"Profile {selected!r} is not configured in {config_path}.")

    if selected is not None:
        profile = profiles[selected]
        env_library = env.get("BOOKLEDGER_LIBRARY_PATH")
        env_calibredb = env.get("BOOKLEDGER_CALIBREDB")
        env_stable_id_column = env.get("BOOKLEDGER_STABLE_ID_COLUMN")
        if env_library or env_calibredb or env_stable_id_column:
            profiles[selected] = Profile(
                name=profile.name,
                id=profile.id,
                backend=profile.backend,
                library_path=Path(env_library).expanduser().resolve() if env_library else profile.library_path,
                calibredb=env_calibredb or profile.calibredb,
                preferred_formats=profile.preferred_formats,
                stable_id_column=env_stable_id_column or profile.stable_id_column,
                classification=profile.classification,
            )
    return Config(config_path, active, profiles, selected)


def write_config(config: Config) -> None:
    config.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lines = [f"schema_version = {SCHEMA_VERSION}"]
    if config.active_profile is not None:
        lines.append(f"active_profile = {json.dumps(config.active_profile)}")
    for profile in config.profiles.values():
        lines.extend(
            [
                "",
                f"[profiles.{json.dumps(profile.name)}]",
                f"id = {json.dumps(str(profile.id))}",
                f"backend = {json.dumps(profile.backend)}",
                f"library_path = {json.dumps(str(profile.library_path))}",
                f"calibredb = {json.dumps(profile.calibredb)}",
                f"stable_id_column = {json.dumps(profile.stable_id_column)}",
                "preferred_formats = [" + ", ".join(json.dumps(item) for item in profile.preferred_formats) + "]",
                "",
                f"[profiles.{json.dumps(profile.name)}.classification]",
                "languages = [" + ", ".join(json.dumps(item) for item in profile.classification.languages) + "]",
                "kinds = [" + ", ".join(json.dumps(item) for item in profile.classification.kinds) + "]",
            ]
        )
        for table_name, aliases in (
            ("kind_aliases", profile.classification.kind_aliases),
            ("language_aliases", profile.classification.language_aliases),
        ):
            if aliases:
                lines.extend(["", f"[profiles.{json.dumps(profile.name)}.classification.{table_name}]"])
                lines.extend(f"{json.dumps(key)} = {json.dumps(value)}" for key, value in sorted(aliases.items()))
    content = "\n".join(lines) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=f".{config.path.name}.", dir=config.path.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, config.path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def add_profile(
    config: Config,
    name: str,
    library_path: Path,
    calibredb: str = "calibredb",
    activate: bool = False,
) -> Config:
    if not name or name in config.profiles:
        raise ConfigError(f"Profile name is empty or already exists: {name!r}.")
    path = library_path.expanduser().resolve()
    if not path.is_dir():
        raise ConfigError(f"Calibre library path is not a directory: {path}")
    profile = Profile(name, uuid4(), "calibre", path, calibredb)
    profiles = {**config.profiles, name: profile}
    active = name if activate or config.active_profile is None else config.active_profile
    result = Config(config.path, active, profiles, name if activate else config.selected_profile)
    write_config(result)
    return result


def rebind_profile(config: Config, name: str, library_path: Path) -> Config:
    if name not in config.profiles:
        raise NotFoundError(f"Profile {name!r} is not configured.")
    path = library_path.expanduser().resolve()
    if not path.is_dir():
        raise ConfigError(f"Calibre library path is not a directory: {path}")
    old = config.profiles[name]
    profiles = {
        **config.profiles,
        name: Profile(name, old.id, old.backend, path, old.calibredb, old.preferred_formats, old.stable_id_column, old.classification),
    }
    result = Config(config.path, config.active_profile, profiles, config.selected_profile)
    write_config(result)
    return result
