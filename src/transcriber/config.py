import socket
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


class ReportConfig(BaseModel):
    """Configuration for the daemon's job reports, sent after its runs (see `job_report.py`)."""

    # Where reports are posted; reports are off while it is unset
    url: str | None = None
    # Sent as a bearer token with each report
    token: str | None = None
    # The job's name, as the endpoint knows it
    job: str = "audio transcriber"
    # The machine the transcriber runs on, as a warning should name it
    host: str = Field(default_factory=socket.gethostname)
    # Where the transcriber's log is, for whoever reads a warning
    log: str = "the transcriber's log"
    # What to check when a warning comes, in order, sent with each report
    advice: list[str] = Field(default_factory=list)
    # How long a recording may wait before a run counts as failed
    warn_after_days: float = Field(default=7.0, gt=0)
    # How often a report is sent while the status stays the same
    interval_hours: float = Field(default=24.0, gt=0)

    @model_validator(mode="after")
    def ensure_token_with_url(self) -> "ReportConfig":
        """Refuse a report url without a token, which the endpoint would refuse at every report."""
        if self.url and not self.token:
            msg = "report.token is required when report.url is set"
            raise ValueError(msg)
        return self

    @property
    def enabled(self) -> bool:
        """Whether reports are sent."""
        return bool(self.url)

    @override
    def __str__(self) -> str:
        """Return a string representation of the ReportConfig, without its token."""
        return (
            f"ReportConfig(url={self.url}, token={'***' if self.token else 'None'}, job={self.job}, host={self.host}, "
            f"warn_after_days={self.warn_after_days}, interval_hours={self.interval_hours}, advice=<{len(self.advice)} lines>)"
        )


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
    report: ReportConfig = Field(default_factory=ReportConfig)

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
