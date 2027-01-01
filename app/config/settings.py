"""Process configuration. Select a profile before reading any local files."""

from collections.abc import Mapping
from functools import cache, cached_property
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import AliasChoices, AnyUrl, Field, SecretStr, field_validator
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

ROOT = Path(__file__).resolve().parents[2]
type Environment = Literal["dev", "staging", "prod"]


class _Selection(BaseSettings):
    """Only the process environment can select the file, never the file itself."""

    model_config = SettingsConfigDict(hide_input_in_errors=True)
    environment: Environment = Field(default="dev", validation_alias="ENVIRONMENT")


@cache
def _read_profile(path: Path) -> dict[str, str]:
    # All three settings models share one read. Keep secrets literal, even
    # when they contain dollar signs. Blank template entries are unset.
    values = dotenv_values(path, encoding="utf-8", interpolate=False)
    return {
        key.lower(): value
        for key, value in values.items()
        if value and key.lower() != "environment"
    }


class _ProfileSource(EnvSettingsSource):
    """Use Pydantic's prefix, alias and type handling without changing os.environ."""

    def __init__(self, settings_cls: type[BaseSettings], profile: Environment):
        self.path = ROOT / f".env.{profile}"
        super().__init__(settings_cls)

    def _load_env_vars(self) -> Mapping[str, str | None]:
        return _read_profile(self.path)


class _ProfileSettings(_Selection):
    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        profile = _Selection().environment
        return (
            init_settings,
            env_settings,
            file_secret_settings,
            _ProfileSource(settings_cls, profile),
        )


class Settings(_ProfileSettings):
    model_config = SettingsConfigDict(env_prefix="PURELY_")

    app_name: str = Field(default="Purely", min_length=1, max_length=100)
    debug: bool = False
    database_url: SecretStr | None = Field(default=None, repr=False, exclude=True)
    # Reserved for services using JWTs. Installation authentication remains opaque.
    jwt_secret: SecretStr | None = Field(
        default=None, min_length=32, repr=False, exclude=True
    )
    database_lock_timeout_ms: int = Field(default=5000, gt=0, le=2_147_483_647)
    database_command_timeout_seconds: float = Field(
        default=30, gt=0, allow_inf_nan=False
    )
    registrations_per_minute: int = Field(default=10, gt=0)
    submissions_per_minute: int = Field(default=30, gt=0)
    polls_per_minute: int = Field(default=60, gt=0)
    max_body_bytes: int = Field(default=32768, gt=0)
    prompt_version: str = Field(default="v1", pattern=r"^\S+$", max_length=128)

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        # PostgresDsn requires a host. asyncpg also accepts local socket URLs
        # with three slashes, so validate them without rewriting the DSN.
        raw = value.get_secret_value()
        url = AnyUrl(raw)
        if (
            url.scheme not in {"postgresql", "postgres"}
            or not raw.startswith(f"{url.scheme}://")
            or not (url.host or (url.path and url.path != "/"))
            or url.fragment is not None
        ):
            raise ValueError("Expected a PostgreSQL connection URL.")
        return value

    def connection_url(self) -> str:
        if not self.database_url:
            raise RuntimeError(
                "Set PURELY_DATABASE_URL in the selected profile or process environment."
            )
        return self.database_url.get_secret_value()


class LLMSettings(_ProfileSettings):
    """Only the worker constructs these settings."""

    model_config = SettingsConfigDict(
        env_prefix="PURELY_LLM_", str_strip_whitespace=True, populate_by_name=True
    )

    provider: Literal["google_genai", "openai"] = "google_genai"
    model: str = Field(min_length=1)
    timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    google_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("GOOGLE_API_KEY", "GEMINI_API_KEY"),
        repr=False,
        exclude=True,
    )
    google_genai_use_vertexai: bool | None = Field(
        default=None, validation_alias="GOOGLE_GENAI_USE_VERTEXAI"
    )
    openai_api_key: SecretStr | None = Field(
        default=None, validation_alias="OPENAI_API_KEY", repr=False, exclude=True
    )


class WorkerSettings(Settings):
    worker_lease_seconds: int = Field(default=180, ge=3, le=86400)
    worker_poll_seconds: float = Field(default=1, gt=0, le=60)
    # One dispatch per job by default. Retries require explicit opt-in.
    worker_max_attempts: int = Field(default=1, ge=1, le=3)


class ApplicationSettings(Settings):
    """Load worker-only credentials and limits once, only in worker processes."""

    @cached_property
    def worker(self) -> WorkerSettings:
        return WorkerSettings()

    @cached_property
    def llm(self) -> LLMSettings:
        return LLMSettings()  # type: ignore[call-arg]  # Required model supplied by settings sources.


settings = ApplicationSettings()
