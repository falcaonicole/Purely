"""Local configuration, precedence and credential handling."""

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import LLMSettings, Settings, WorkerSettings
from app.llm.factory import build_provider
from app.llm.schemas import AnalysisBatch


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("PURELY_") or name in {
            "GOOGLE_API_KEY",
            "GEMINI_API_KEY",
            "OPENAI_API_KEY",
            "GOOGLE_GENAI_USE_VERTEXAI",
        }:
            monkeypatch.delenv(name)


def test_example_leaves_database_and_credentials_unset(dev_config, monkeypatch):
    example = Path(__file__).parents[1] / ".env.example"
    dev_config.write_bytes(example.read_bytes())
    monkeypatch.chdir(dev_config.parent.parent)
    assert Settings().database_url is None
    assert WorkerSettings().worker_max_attempts == 1
    llm = LLMSettings()
    assert llm.provider == "google_genai" and llm.model == "gemini-3.1-flash-lite"
    assert llm.timeout_seconds == 120
    with pytest.raises(RuntimeError, match="GOOGLE_API_KEY"):
        build_provider(llm, AnalysisBatch)


def test_default_provider_timeout():
    assert LLMSettings(model="test-model").timeout_seconds == 120


def test_local_profile_and_overrides(dev_config, monkeypatch):
    dev_config.write_text("""
PURELY_DATABASE_URL=postgresql:///local
PURELY_PROMPT_VERSION=custom
PURELY_WORKER_MAX_ATTEMPTS=2
PURELY_WORKER_LEASE_SECONDS=100
PURELY_LLM_MODEL=local-model
GOOGLE_API_KEY=local-secret
GOOGLE_GENAI_USE_VERTEXAI=false
PURELY_LLM_TIMEOUT_SECONDS=90
""")
    api = Settings()
    worker = WorkerSettings()
    llm = LLMSettings()
    assert api.connection_url() == worker.connection_url() == "postgresql:///local"
    assert api.prompt_version == worker.prompt_version == "custom"
    assert worker.worker_lease_seconds == 100 and worker.worker_max_attempts == 2
    assert llm.google_api_key.get_secret_value() == "local-secret"
    assert llm.timeout_seconds == 90
    assert "local-secret" not in repr(llm) + llm.model_dump_json()
    assert not hasattr(api, "google_api_key")
    monkeypatch.setenv("PURELY_DATABASE_URL", "postgresql:///env")
    monkeypatch.setenv("PURELY_WORKER_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("PURELY_LLM_MODEL", "env-model")
    monkeypatch.setenv("GEMINI_API_KEY", "fallback-secret")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    assert Settings().connection_url() == "postgresql:///env"
    assert WorkerSettings().worker_max_attempts == 1
    assert LLMSettings().google_genai_use_vertexai is True
    assert LLMSettings().google_api_key.get_secret_value() == "fallback-secret"
    monkeypatch.setenv("GOOGLE_API_KEY", "env-secret")
    assert LLMSettings().google_api_key.get_secret_value() == "env-secret"
    assert LLMSettings().model == "env-model"
    assert LLMSettings(model="explicit").model == "explicit"


@pytest.mark.parametrize("provider", ["google_genai", "openai"])
def test_sdk_receives_only_selected_key(dev_config, monkeypatch, provider):
    dev_config.write_text(f"""
PURELY_LLM_PROVIDER={provider}
PURELY_LLM_MODEL=test-model
GOOGLE_API_KEY=fake-google
GOOGLE_GENAI_USE_VERTEXAI=false
OPENAI_API_KEY=fake-openai
""")
    from app.llm import factory

    create = factory.init_chat_model
    options = {}

    def capture(*args, **kwargs):
        options.update(kwargs)
        return create(*args, **kwargs)

    monkeypatch.setattr(factory, "init_chat_model", capture)
    build_provider(LLMSettings(), AnalysisBatch)
    assert options["api_key"].get_secret_value() == (
        "fake-google" if provider == "google_genai" else "fake-openai"
    )
    assert options.get("vertexai") is (False if provider == "google_genai" else None)
    assert "GOOGLE_API_KEY" not in os.environ and "OPENAI_API_KEY" not in os.environ


def test_env_only_deployment_without_profile_file(monkeypatch):
    monkeypatch.setenv("PURELY_DATABASE_URL", "postgresql:///env")
    monkeypatch.setenv("PURELY_LLM_MODEL", "env-model")
    assert WorkerSettings().connection_url() == "postgresql:///env"
    assert LLMSettings().model == "env-model"


@pytest.mark.parametrize(
    "field", ["PURELY_LLM_TIMEOUT_SECONDS", "GOOGLE_GENAI_USE_VERTEXAI"]
)
def test_errors_do_not_echo_provider_secrets(dev_config, field):
    dev_config.write_text(
        f"PURELY_LLM_MODEL=fake\nGOOGLE_API_KEY=private-key\n{field}=secret\n"
    )
    with pytest.raises(ValidationError) as error:
        LLMSettings()
    assert "secret" not in str(error.value)
    assert "private-key" not in str(error.value)


def test_worker_configuration_does_not_block_api(dev_config):
    dev_config.write_text("PURELY_WORKER_MAX_ATTEMPTS=9\nPURELY_LLM_MODEL=\n")
    assert Settings().prompt_version == "v1"
    with pytest.raises(ValidationError):
        WorkerSettings()
    with pytest.raises(ValidationError):
        LLMSettings()


@pytest.mark.parametrize("profile", ["dev", "staging", "prod"])
def test_selects_one_profile_and_reuses_it_across_roles(
    dev_config, monkeypatch, profile
):
    from app.config.settings import ApplicationSettings, _read_profile
    from app.main import create_app

    for name in ("dev", "staging", "prod"):
        (dev_config.parent / f".env.{name}").write_text(f"""
PURELY_APP_NAME="Purely {name}"
PURELY_DATABASE_URL=postgresql://user:fake-password@localhost:5432/{name}
PURELY_DEBUG=true
PURELY_MAX_BODY_BYTES=8192
PURELY_JWT_SECRET={"x" * 32}
PURELY_WORKER_MAX_ATTEMPTS=2
PURELY_LLM_MODEL=test-{name}
GOOGLE_API_KEY='fake-{name}-${{literal}}'
GOOGLE_GENAI_USE_VERTEXAI=false
""")
    monkeypatch.setenv("ENVIRONMENT", profile)
    monkeypatch.chdir(dev_config.parent.parent)
    cfg = ApplicationSettings()
    assert cfg.environment == cfg.worker.environment == cfg.llm.environment == profile
    assert cfg.connection_url() == cfg.worker.connection_url()
    assert cfg.connection_url().endswith("/" + profile)
    assert cfg.worker.worker_max_attempts == 2
    assert cfg.llm.model == f"test-{profile}"
    assert cfg.llm.google_api_key.get_secret_value() == f"fake-{profile}-${{literal}}"
    assert cfg.llm.google_genai_use_vertexai is False
    assert cfg.max_body_bytes == 8192
    assert cfg.jwt_secret.get_secret_value() == "x" * 32
    assert cfg.worker is cfg.worker and cfg.llm is cfg.llm
    assert _read_profile.cache_info().misses == 1
    api = create_app(cfg)
    assert api.state.settings is cfg and api.title == f"Purely {profile}" and api.debug
    assert "fake-password" not in repr(cfg) + cfg.model_dump_json()
    assert "jwt_secret" not in cfg.model_dump()
    assert "GOOGLE_API_KEY" not in os.environ


def test_default_dev_profile_and_precedence(dev_config, monkeypatch):
    from app.config.settings import ApplicationSettings

    monkeypatch.delenv("ENVIRONMENT")
    dev_config.write_text("""
PURELY_PROMPT_VERSION=file-version
ENVIRONMENT=prod
PURELY_DATABASE_URL=postgresql:///file
PURELY_LLM_MODEL=file-model
GOOGLE_API_KEY=file-key
PURELY_WORKER_MAX_ATTEMPTS=2
""")
    cfg = ApplicationSettings()
    assert cfg.environment == "dev"
    assert cfg.prompt_version == "file-version"
    assert cfg.connection_url() == "postgresql:///file"
    assert cfg.llm.model == "file-model"
    assert cfg.llm.google_api_key.get_secret_value() == "file-key"
    monkeypatch.setenv("PURELY_DATABASE_URL", "postgresql:///process")
    monkeypatch.setenv("PURELY_WORKER_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("PURELY_LLM_MODEL", "process-model")
    monkeypatch.setenv("GEMINI_API_KEY", "process-key")
    overridden = ApplicationSettings()
    assert overridden.connection_url() == "postgresql:///process"
    assert overridden.llm.model == "process-model"
    assert overridden.llm.google_api_key.get_secret_value() == "process-key"
    assert overridden.worker.worker_max_attempts == 1


@pytest.mark.parametrize("profile", ["staging", "prod"])
@pytest.mark.asyncio
async def test_non_dev_never_falls_back_to_dev_or_contacts_db_without_url(
    dev_config, monkeypatch, profile
):
    from app.main import create_app

    dev_config.write_text("PURELY_DATABASE_URL=postgresql:///local")
    (dev_config.parent / ".env").write_text("PURELY_DATABASE_URL=postgresql:///other")
    monkeypatch.setenv("ENVIRONMENT", profile)
    api = create_app(Settings())
    with pytest.raises(RuntimeError, match="PURELY_DATABASE_URL"):
        async with api.router.lifespan_context(api):
            pytest.fail("Unexpected startup")
    monkeypatch.setenv("PURELY_DATABASE_URL", "postgresql:///injected")
    assert Settings().connection_url() == "postgresql:///injected"


@pytest.mark.parametrize("profile", ["production", "../dev", "", "qa"])
def test_invalid_environment_fails_before_reading_files(monkeypatch, profile):
    from app.config.settings import _read_profile

    monkeypatch.setenv("ENVIRONMENT", profile)
    with pytest.raises(ValidationError, match="ENVIRONMENT"):
        Settings()
    assert _read_profile.cache_info().misses == 0


@pytest.mark.parametrize(
    "bad_setting",
    [
        "PURELY_DATABASE_URL=mysql://user:secret@host/database",
        "PURELY_DATABASE_URL=postgresql://host:secret/db",
        "PURELY_DATABASE_URL=not-a-url-secret",
        "PURELY_JWT_SECRET=secret",
        "PURELY_DEBUG=secret",
        "PURELY_MAX_BODY_BYTES=0",
    ],
)
def test_invalid_profile_values_are_rejected_without_leaks(dev_config, bad_setting):
    dev_config.write_text(bad_setting)
    with pytest.raises(ValidationError) as exc:
        Settings()
    assert "secret" not in str(exc.value).lower().replace("jwt_secret", "")


def test_application_reuses_singleton_and_allows_injection():
    from app.config.settings import settings
    from app.main import app, create_app

    assert app.state.settings is create_app().state.settings is settings
    override = Settings(app_name="Override")
    assert create_app(override).state.settings is override
