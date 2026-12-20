"""Central application configuration.

Environment variables are read once through :func:`get_settings`.  Callers that
need deterministic configuration in tests can construct :class:`Settings`
directly with :meth:`Settings.from_env`.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DEFAULT_DATABASE_URL = "postgresql+psycopg://postgres:postgres@localhost:5432/pipeline"


def _as_bool(value: str | None, *, default: bool = False) -> bool:
    """Parse a conventional environment-variable boolean."""
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes"}


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime configuration and canonical local-development paths."""

    project_root: Path
    app_environment: str
    data_dir: Path
    object_store_dir: Path
    target_schemas_dir: Path
    output_folders_dir: Path
    work_dir: Path
    static_dir: Path
    templates_dir: Path
    database_url: str
    mapping_model: str
    pipeline_model: str
    pipeline_repair_model: str
    pipeline_model_timeout_seconds: int
    embedding_model: str
    clerk_publishable_key: str
    clerk_secret_key: str | None
    clerk_issuer: str
    clerk_audience: str
    clerk_cli_oauth_client_id: str
    clerk_jwks_url: str
    clerk_sign_in_url: str
    clerk_jwt_template: str
    session_secret_key: str
    session_max_age_seconds: int
    session_cookie_secure: bool
    auth_bypass_local: bool
    ui_preview_local: bool
    pipeline_execution_timeout_seconds: int
    candidate_worker_url: str
    pipeline_generator: str
    agent_timeout_seconds: int
    agent_provider_runtime: str
    max_upload_size_bytes: int
    max_source_files: int
    max_total_upload_size_bytes: int
    byok_encryption_key: str | None
    bootstrap_admin_emails: frozenset[str]
    gcs_bucket: str
    google_oauth_client_id: str
    google_oauth_client_secret: str | None
    google_oauth_redirect_uri: str
    google_picker_api_key: str
    google_picker_app_id: str

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        project_root: Path | None = None,
    ) -> Settings:
        """Build settings from an environment mapping."""
        values = os.environ if env is None else env
        default_root = Path(__file__).resolve().parents[2]
        configured_root: str | Path = (
            project_root
            if project_root is not None
            else values.get("PIPELINE_PROJECT_ROOT", str(default_root))
        )
        root = Path(configured_root).resolve()
        pipeline_model = values.get("PIPELINE_MODEL", "").strip() or "gpt-6.2-sol"
        pipeline_repair_model = (
            values.get("PIPELINE_REPAIR_MODEL", "").strip() or pipeline_model
        )
        pipeline_model_timeout_seconds = int(
            values.get("PIPELINE_MODEL_TIMEOUT_SECONDS", "90")
        )
        if not 1 <= pipeline_model_timeout_seconds <= 120:
            raise ValueError(
                "PIPELINE_MODEL_TIMEOUT_SECONDS must be between 1 and 120 to leave "
                "room for three attempts and worker execution within the "
                "request timeout"
            )
        data_dir = Path(values.get("PIPELINE_DATA_DIR", root / "data")).resolve()
        pipeline_generator = values.get("PIPELINE_GENERATOR", "opencode")
        if pipeline_generator not in {"legacy", "opencode"}:
            raise ValueError("PIPELINE_GENERATOR must be legacy or opencode")
        agent_timeout_seconds = int(values.get("AGENT_TIMEOUT_SECONDS", "240"))
        if not 30 <= agent_timeout_seconds <= 300:
            raise ValueError("AGENT_TIMEOUT_SECONDS must be between 30 and 300")
        agent_provider_runtime = values.get("AGENT_PROVIDER_RUNTIME", "openai")
        if agent_provider_runtime not in {"openai", "openai-compatible"}:
            raise ValueError(
                "AGENT_PROVIDER_RUNTIME must be openai or openai-compatible"
            )
        app_environment = values.get("APP_ENVIRONMENT", "local").lower()
        session_secret_key = values.get("SESSION_SECRET_KEY")
        auth_bypass_local = _as_bool(values.get("AUTH_BYPASS_LOCAL"))
        ui_preview_local = _as_bool(values.get("UI_PREVIEW_LOCAL"))
        session_cookie_secure = _as_bool(values.get("SESSION_COOKIE_SECURE"))
        bootstrap_admin_emails = frozenset(
            email.strip().lower()
            for email in values.get("BOOTSTRAP_ADMIN_EMAILS", "").split(",")
            if email.strip()
        )
        if app_environment == "production":
            if not session_secret_key:
                raise ValueError("SESSION_SECRET_KEY is required in production")
            if auth_bypass_local:
                raise ValueError("AUTH_BYPASS_LOCAL must be false in production")
            if not session_cookie_secure:
                raise ValueError("SESSION_COOKIE_SECURE must be true in production")
            if not bootstrap_admin_emails:
                raise ValueError("BOOTSTRAP_ADMIN_EMAILS is required in production")
            if not values.get("BYOK_ENCRYPTION_KEY"):
                raise ValueError("BYOK_ENCRYPTION_KEY is required in production")
            if not values.get("CLERK_SECRET_KEY"):
                raise ValueError("CLERK_SECRET_KEY is required in production")
            worker_url = values.get("CANDIDATE_WORKER_URL", "")
            if worker_url and not worker_url.startswith("https://"):
                raise ValueError("CANDIDATE_WORKER_URL must use HTTPS in production")

        return cls(
            project_root=root,
            app_environment=app_environment,
            data_dir=data_dir,
            object_store_dir=Path(
                values.get("OBJECT_STORE_DIR", data_dir / "object-store")
            ).resolve(),
            target_schemas_dir=Path(
                values.get("TARGET_SCHEMAS_DIR", data_dir / "target-schemas")
            ).resolve(),
            output_folders_dir=Path(
                values.get("OUTPUT_FOLDERS_DIR", data_dir / "output-folders")
            ).resolve(),
            work_dir=Path(values.get("WORK_DIR", "/tmp/pipeline-work")).resolve(),
            static_dir=Path(
                values.get("STATIC_DIR", root / "backend" / "static")
            ).resolve(),
            templates_dir=Path(
                values.get("TEMPLATES_DIR", root / "backend" / "templates")
            ).resolve(),
            database_url=values.get("DATABASE_URL", DEFAULT_DATABASE_URL),
            mapping_model=values.get("MAPPING_MODEL", "gpt-4o-mini"),
            pipeline_model=pipeline_model,
            pipeline_repair_model=pipeline_repair_model,
            pipeline_model_timeout_seconds=pipeline_model_timeout_seconds,
            embedding_model=values.get("EMBEDDING_MODEL", "text-embedding-3-small"),
            clerk_publishable_key=values.get("CLERK_PUBLISHABLE_KEY", ""),
            clerk_secret_key=values.get("CLERK_SECRET_KEY"),
            clerk_issuer=values.get("CLERK_ISSUER", ""),
            clerk_audience=values.get("CLERK_AUDIENCE", ""),
            clerk_cli_oauth_client_id=values.get("CLERK_CLI_OAUTH_CLIENT_ID", ""),
            clerk_jwks_url=values.get("CLERK_JWKS_URL", ""),
            clerk_sign_in_url=values.get("CLERK_SIGN_IN_URL", ""),
            clerk_jwt_template=values.get("CLERK_JWT_TEMPLATE", "pipeline-beta"),
            session_secret_key=session_secret_key or secrets.token_urlsafe(32),
            session_max_age_seconds=int(values.get("SESSION_MAX_AGE", "86400")),
            session_cookie_secure=session_cookie_secure,
            auth_bypass_local=auth_bypass_local,
            ui_preview_local=ui_preview_local,
            pipeline_execution_timeout_seconds=int(
                values.get("PIPELINE_EXECUTION_TIMEOUT_SECONDS", "120")
            ),
            candidate_worker_url=values.get("CANDIDATE_WORKER_URL", ""),
            pipeline_generator=pipeline_generator,
            agent_timeout_seconds=agent_timeout_seconds,
            agent_provider_runtime=agent_provider_runtime,
            max_upload_size_bytes=int(values.get("MAX_UPLOAD_SIZE_BYTES", "52428800")),
            max_source_files=int(values.get("MAX_SOURCE_FILES", "10")),
            max_total_upload_size_bytes=int(
                values.get("MAX_TOTAL_UPLOAD_SIZE_BYTES", "104857600")
            ),
            byok_encryption_key=values.get("BYOK_ENCRYPTION_KEY"),
            bootstrap_admin_emails=bootstrap_admin_emails,
            gcs_bucket=values.get("GCS_BUCKET", ""),
            google_oauth_client_id=values.get("GOOGLE_OAUTH_CLIENT_ID", ""),
            google_oauth_client_secret=values.get("GOOGLE_OAUTH_CLIENT_SECRET"),
            google_oauth_redirect_uri=values.get("GOOGLE_OAUTH_REDIRECT_URI", ""),
            google_picker_api_key=values.get("GOOGLE_PICKER_API_KEY", ""),
            google_picker_app_id=values.get("GOOGLE_PICKER_APP_ID", ""),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings instance."""
    return Settings.from_env()
