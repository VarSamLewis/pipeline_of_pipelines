"""Configuration keeps the candidate worker optional in production."""

from __future__ import annotations

import pytest
from config import Settings  # noqa: E402


def test_default_models_keep_mapping_small_and_pipeline_large(tmp_path) -> None:
    settings = Settings.from_env({}, project_root=tmp_path)
    assert settings.mapping_model == "gpt-4o-mini"
    assert settings.pipeline_model == "gpt-6.2-sol"
    assert settings.pipeline_repair_model == "gpt-6.2-sol"
    assert settings.embedding_model == "text-embedding-3-small"
    assert settings.pipeline_model_timeout_seconds == 90


def test_stage_models_are_independent(tmp_path) -> None:
    settings = Settings.from_env(
        {
            "MAPPING_MODEL": "mapping-model",
            "PIPELINE_MODEL": "generation-model",
            "PIPELINE_REPAIR_MODEL": "repair-model",
            "EMBEDDING_MODEL": "embedding-model",
            "PIPELINE_MODEL_TIMEOUT_SECONDS": "40",
        },
        project_root=tmp_path,
    )
    assert settings.mapping_model == "mapping-model"
    assert settings.pipeline_model == "generation-model"
    assert settings.pipeline_repair_model == "repair-model"
    assert settings.embedding_model == "embedding-model"
    assert settings.pipeline_model_timeout_seconds == 40


@pytest.mark.parametrize("repair_model", ["", "   "])
def test_empty_repair_model_reuses_generation_model(
    tmp_path, repair_model: str
) -> None:
    settings = Settings.from_env(
        {
            "PIPELINE_MODEL": "custom-code-model",
            "PIPELINE_REPAIR_MODEL": repair_model,
        },
        project_root=tmp_path,
    )
    assert settings.pipeline_repair_model == "custom-code-model"


@pytest.mark.parametrize("timeout", ["0", "-1", "121"])
def test_pipeline_timeout_preserves_request_budget(tmp_path, timeout: str) -> None:
    with pytest.raises(ValueError, match="between 1 and 120"):
        Settings.from_env(
            {"PIPELINE_MODEL_TIMEOUT_SECONDS": timeout}, project_root=tmp_path
        )


def _production_env(**overrides: str) -> dict[str, str]:
    """A minimal valid production environment."""
    env = {
        "APP_ENVIRONMENT": "production",
        "SESSION_SECRET_KEY": "production-session-secret",
        "SESSION_COOKIE_SECURE": "true",
        "BOOTSTRAP_ADMIN_EMAILS": "admin@example.com",
        "BYOK_ENCRYPTION_KEY": "production-byok-key",
        "CLERK_SECRET_KEY": "sk_test_example",
    }
    env.update(overrides)
    return env


def test_production_allows_unconfigured_candidate_worker(tmp_path) -> None:
    """The worker is opt-in: production boots without it wired."""
    settings = Settings.from_env(_production_env(), project_root=tmp_path)
    assert settings.candidate_worker_url == ""


def test_production_rejects_non_https_candidate_worker(tmp_path) -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        Settings.from_env(
            _production_env(CANDIDATE_WORKER_URL="http://worker.internal/execute"),
            project_root=tmp_path,
        )


def test_production_accepts_https_candidate_worker(tmp_path) -> None:
    settings = Settings.from_env(
        _production_env(CANDIDATE_WORKER_URL="https://worker.example.run.app"),
        project_root=tmp_path,
    )
    assert settings.candidate_worker_url == "https://worker.example.run.app"


def test_opencode_is_default_and_uses_the_existing_worker_url(tmp_path) -> None:
    defaults = Settings.from_env({}, project_root=tmp_path)
    assert defaults.pipeline_generator == "opencode"
    settings = Settings.from_env(
        {
            "PIPELINE_GENERATOR": "opencode",
            "CANDIDATE_WORKER_URL": "https://worker.example.run.app",
            "AGENT_PROVIDER_RUNTIME": "openai-compatible",
            "AGENT_TIMEOUT_SECONDS": "300",
        },
        project_root=tmp_path,
    )
    assert settings.pipeline_generator == "opencode"
    assert settings.agent_provider_runtime == "openai-compatible"
    assert settings.agent_timeout_seconds == 300


@pytest.mark.parametrize(
    "values",
    [
        {"PIPELINE_GENERATOR": "other"},
        {"AGENT_PROVIDER_RUNTIME": "other"},
        {"AGENT_TIMEOUT_SECONDS": "0"},
        {"AGENT_TIMEOUT_SECONDS": "301"},
    ],
)
def test_invalid_agent_configuration_is_rejected(tmp_path, values) -> None:
    with pytest.raises(ValueError):
        Settings.from_env(values, project_root=tmp_path)
