from pathlib import Path
from typing import ClassVar, override
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)


class GeneralConfig(BaseModel):
    """Configuration for general settings."""

    input_dir: Path
    store_dir: Path
    min_length_seconds: float  # 0 means disabled
    remove_short_files: bool
    timezone: ZoneInfo
    safe_delete: bool
    merge_max_hours: float # The max time difference in hours between two recordings to be merged into the same bundle. 0 means disabled.

    @override
    def __str__(self) -> str:
        """Return a string representation of the GeneralConfig."""
        return (
            f"GeneralConfig(input_dir={self.input_dir}, store_dir={self.store_dir}, "
            f"min_length_seconds={self.min_length_seconds or 'disabled'}, "
            f"remove_short_files={self.remove_short_files}, "
            f"merge_max_hours={self.merge_max_hours})"
        )


class TextConfig(BaseModel):
    """Configuration for text-related settings."""

    summary_enabled: bool
    api_base_url: str
    model: str
    api_key: str
    extra_context: str | None = None

    @model_validator(mode="after")
    def ensure_trailing_slash(self) -> "TextConfig":
        """Ensure the API base URL ends with a trailing slash."""
        if self.api_base_url and not self.api_base_url.endswith("/"):
            self.api_base_url += "/"
        return self

    @override
    def __str__(self) -> str:
        """Return a string representation of the TextConfig."""
        return (
            f"TextConfig(summary_enabled={self.summary_enabled}, api_base_url={self.api_base_url}, "
            f"model={self.model}, api_key={'***' if self.api_key else 'None'}, "
            f"extra_context={'None' if self.extra_context is None else f'<{len(self.extra_context)} characters>'})"
        )


class AudioConfig(BaseModel):
    """Configuration for audio-related settings."""

    api_base_url: str
    model: str
    api_key: str
    stream: bool

    @model_validator(mode="after")
    def ensure_trailing_slash(self) -> "AudioConfig":
        """Ensure the API base URL ends with a trailing slash."""
        if self.api_base_url and not self.api_base_url.endswith("/"):
            self.api_base_url += "/"
        return self

    @override
    def __str__(self) -> str:
        """Return a string representation of the AudioConfig."""
        return (
            f"AudioConfig(api_base_url={self.api_base_url}, model={self.model}, "
            f"api_key={'***' if self.api_key else 'None'}, stream={self.stream})"
        )


class HttpConfig(BaseModel):
    """Configuration for the local action-request HTTP transport."""

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)


default_toml_file = Path(__file__).parent / "config.default.toml"
if not default_toml_file.exists():
    error_msg = f"Default configuration file not found: {default_toml_file}"
    raise FileNotFoundError(error_msg)

# Looked up in the current working directory
CUSTOM_TOML_FILE = Path("config.custom.toml")


class TranscribeConfig(BaseSettings):
    """All settings for the transcriber.

    Values come from the packaged `config.default.toml`, environment variables prefixed
    with `TRANSCRIBER_` (using `__` as a nested delimiter) and `config.custom.toml`.
    The hand-edited file has the last word, so a deployment can manage its settings
    through the environment without overriding what was set by hand.

    Priority (highest to lowest):
    1. `config.custom.toml` in the working directory
    2. Environment variables (TRANSCRIBER_*)
    3. The packaged `config.default.toml`
    4. Default values in model
    """

    model_config : ClassVar[SettingsConfigDict] = SettingsConfigDict(
        env_prefix="TRANSCRIBER_",
        env_nested_delimiter="__",
        extra="forbid",
    )

    general: GeneralConfig
    text: TextConfig
    audio: AudioConfig
    http: HttpConfig = Field(default_factory=HttpConfig)

    @classmethod
    @override
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Customize the sources for settings.

        Earlier sources win: the custom TOML comes before the environment, the packaged defaults after it.
        """
        return (
            init_settings,
            TomlConfigSettingsSource(settings_cls, toml_file=CUSTOM_TOML_FILE),
            env_settings,
            dotenv_settings,
            file_secret_settings,
            TomlConfigSettingsSource(settings_cls, toml_file=default_toml_file),
        )

    def get_min_audio_length_seconds(self) -> float | None:
        """Return the minimal audio length in seconds to process, or None if disabled.

        Returns:
            float | None: The minimal audio length in seconds, or None if disabled.

        """
        return self.general.min_length_seconds if self.general.min_length_seconds > 0.0 else None
