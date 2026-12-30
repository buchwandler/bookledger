from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from bookledger.config import (
    ClassificationConfig,
    Config,
    add_profile,
    load_config,
    rebind_profile,
    write_config,
)
from bookledger.errors import ConfigError, NotFoundError


def test_config_precedence_and_relative_library_path(tmp_path: Path) -> None:
    config_path = tmp_path / "settings" / "config.toml"
    library = tmp_path / "library"
    library.mkdir(parents=True)
    config = Config(config_path, None, {}, None)
    config = add_profile(config, "personal", library, activate=True)

    loaded = load_config(config_path, environ={})
    assert loaded.active_profile == "personal"
    assert loaded.profile is not None
    assert loaded.profile.library_path == library.resolve()
    assert loaded.profile.id == config.profiles["personal"].id


def test_cli_profile_overrides_environment_and_active_profile(tmp_path: Path) -> None:
    library_a = tmp_path / "a"
    library_b = tmp_path / "b"
    library_a.mkdir()
    library_b.mkdir()
    config = add_profile(Config(tmp_path / "config.toml", None, {}, None), "a", library_a, activate=True)
    config = add_profile(config, "b", library_b)
    write_config(config)

    selected = load_config(config.path, "a", {"BOOKLEDGER_PROFILE": "b"})
    assert selected.selected_profile == "a"


def test_environment_overrides_profile_without_persisting(tmp_path: Path) -> None:
    library = tmp_path / "library"
    override = tmp_path / "override"
    library.mkdir()
    override.mkdir()
    config = add_profile(Config(tmp_path / "config.toml", None, {}, None), "personal", library, activate=True)
    loaded = load_config(config.path, environ={"BOOKLEDGER_LIBRARY_PATH": str(override)})
    assert loaded.profile is not None
    assert loaded.profile.library_path == override.resolve()
    assert config.profiles["personal"].library_path == library.resolve()


def test_rebind_preserves_profile_identity_and_requires_existing_path(tmp_path: Path) -> None:
    library = tmp_path / "library"
    other = tmp_path / "other"
    library.mkdir()
    other.mkdir()
    config = add_profile(Config(tmp_path / "config.toml", None, {}, None), "personal", library, activate=True)
    rebound = rebind_profile(config, "personal", other)
    assert rebound.profiles["personal"].id == config.profiles["personal"].id
    assert rebound.profiles["personal"].library_path == other.resolve()
    with pytest.raises(ConfigError, match="not a directory"):
        rebind_profile(rebound, "personal", tmp_path / "missing")


def test_invalid_or_unknown_profile_is_rejected(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text('schema_version = 1\nactive_profile = "missing"\n', encoding="utf-8")
    with pytest.raises(NotFoundError, match="not configured"):
        load_config(config_path, environ={})


def test_classification_taxonomy_round_trips_with_aliases(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    config = add_profile(Config(tmp_path / "config.toml", None, {}, None), "personal", library, activate=True)
    profile = replace(
        config.profiles["personal"],
        classification=ClassificationConfig(
            languages=("eng", "deu"),
            kinds=("fiction", "comic"),
            kind_aliases={"graphic novel": "comic"},
            language_aliases={"english": "eng"},
        ),
    )
    write_config(Config(config.path, config.active_profile, {"personal": profile}, config.selected_profile))

    loaded = load_config(config.path, environ={})
    assert loaded.profile is not None
    assert loaded.profile.classification.kind_aliases == {"graphic novel": "comic"}
    assert loaded.profile.classification.language_aliases == {"english": "eng"}


def test_config_file_is_private_on_posix(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    config = add_profile(Config(tmp_path / "config.toml", None, {}, None), "personal", library, activate=True)
    if os.name != "nt":


        assert config.path.stat().st_mode & 0o777 == 0o600

def test_stable_id_column_round_trips_and_can_be_overridden(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    config = add_profile(Config(tmp_path / "config.toml", None, {}, None), "personal", library, activate=True)
    profile = replace(config.profiles["personal"], stable_id_column="bookledger_uuid")
    configured = Config(config.path, config.active_profile, {"personal": profile}, config.selected_profile)
    write_config(configured)

    persisted = load_config(config.path, environ={})
    overridden = load_config(config.path, environ={"BOOKLEDGER_STABLE_ID_COLUMN": "external_id"})
    assert persisted.profile is not None
    assert persisted.profile.stable_id_column == "bookledger_uuid"
    assert overridden.profile is not None
    assert overridden.profile.stable_id_column == "external_id"
    assert persisted.profile.stable_id_column == "bookledger_uuid"
