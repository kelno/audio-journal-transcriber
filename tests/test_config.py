"""Tests for the order in which the settings sources win."""

from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from transcriber.config import CUSTOM_TOML_FILE, TranscribeConfig

REQUIRED_ENV = {
    "TRANSCRIBER_TEXT__API_BASE_URL": "http://text.example/v1",
    "TRANSCRIBER_TEXT__API_KEY": "text-key",
    "TRANSCRIBER_TEXT__MODEL": "env-model",
    "TRANSCRIBER_AUDIO__API_BASE_URL": "http://audio.example/v1",
    "TRANSCRIBER_AUDIO__API_KEY": "audio-key",
    "TRANSCRIBER_AUDIO__MODEL": "audio-model",
    "TRANSCRIBER_AUDIO__STREAM": "false",
}


@pytest.fixture
def env_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run in an empty working directory, with the required settings in the environment."""
    monkeypatch.chdir(tmp_path)
    for name, value in REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    return tmp_path


def test_custom_toml_wins_over_environment(env_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A value set by hand in config.custom.toml beats the same setting in the environment."""
    monkeypatch.setenv("TRANSCRIBER_TEXT__EXTRA_CONTEXT", "from env")
    (env_config_dir / CUSTOM_TOML_FILE).write_text('[text]\nextra_context = "from toml"\n', encoding="utf-8")

    config = TranscribeConfig()  # pyright: ignore[reportCallIssue]

    assert config.text.extra_context == "from toml"
    assert config.text.model == "env-model"


def test_environment_wins_over_packaged_defaults(env_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment beats the packaged defaults when config.custom.toml doesn't set the value."""
    assert not (env_config_dir / CUSTOM_TOML_FILE).exists()
    monkeypatch.setenv("TRANSCRIBER_GENERAL__TIMEZONE", "Europe/Paris")

    config = TranscribeConfig()  # pyright: ignore[reportCallIssue]

    assert config.general.timezone == ZoneInfo("Europe/Paris")
