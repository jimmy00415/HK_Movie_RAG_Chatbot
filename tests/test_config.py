from pathlib import Path

import pytest

from hk_movie_rag.config import ConfigError, Settings


def test_settings_loads_fixed_release_contract(repo_root: Path) -> None:
    settings = Settings.load(repo_root)
    assert settings.release_version == "v1.2"
    assert settings.expected.release_movies == 4658
    assert settings.gcp.project_id == "motionexpaiweb"
    assert settings.gcp.region == "us-central1"


def test_resolve_input_rejects_escape(repo_root: Path) -> None:
    settings = Settings.load(repo_root)
    with pytest.raises(ConfigError, match="outside workspace"):
        settings.resolve_input("../outside.csv")
