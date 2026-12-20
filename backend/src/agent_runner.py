"""Bounded wire contract and HTTP adapter for the disposable OpenCode worker."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import httpx
from pipeline_diagnostics import PipelineExecutionError, safe_error_text
from pydantic import BaseModel, Field, SecretStr

MAX_DIAGNOSTIC_BYTES = 2 * 1024 * 1024
MAX_AGENT_SECONDS = 300
ProviderRuntime = Literal["openai", "openai-compatible"]


class AgentProvider(BaseModel):
    """Credentials travel only over authenticated transport, never in repr/logs."""

    model: str = Field(min_length=1, max_length=200)
    base_url: str = Field(min_length=1, max_length=2048)
    api_key: SecretStr
    runtime: ProviderRuntime = "openai"

    def upstream_model(self) -> str:
        return self.model.removeprefix("openai/")

    def configuration(self) -> dict[str, Any]:
        """Register the model explicitly, without persisting the actual secret."""
        if not self.api_key.get_secret_value().strip() or not self.upstream_model():
            raise ValueError("A provider credential and model are required")
        if (
            self.upstream_model() == self.api_key.get_secret_value()
            or self.upstream_model().startswith("sk-")
        ):
            raise ValueError("Model must be a model identifier, not an API key")
        endpoint = urlsplit(self.base_url)
        if (
            endpoint.scheme != "https"
            or not endpoint.hostname
            or endpoint.username
            or endpoint.password
            or endpoint.query
            or endpoint.fragment
        ):
            raise ValueError(
                "Agent provider requires an HTTPS endpoint without credentials"
            )
        model = self.upstream_model()
        return {
            "$schema": "https://opencode.ai/config.json",
            "model": f"openai/{model}",
            "providers": {
                "openai": {
                    "env": ["OPENAI_API_KEY"],
                    "package": f"@opencode/ai/providers/{self.runtime}",
                    "settings": {
                        "baseURL": "{env:OPENAI_BASE_URL}",
                        "apiKey": "{env:OPENAI_API_KEY}",
                    },
                    "models": {
                        model: {"modelID": model, "capabilities": {"tools": True}}
                    },
                }
            },
        }


class AgentRequest(BaseModel):
    attempt_id: uuid.UUID
    provider: AgentProvider
    mapping: dict[str, Any]
    sources: dict[str, str]
    timeout_seconds: int = Field(default=240, ge=30, le=MAX_AGENT_SECONDS)


class AgentResult(BaseModel):
    attempt_id: uuid.UUID
    status: Literal["completed", "setup_failed", "failed", "timed_out"]
    script: str = Field(default="", max_length=100 * 1024)
    outputs: dict[str, str] = Field(default_factory=dict)
    diagnostics: dict[str, str] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class AgentDispatchUncertainError(PipelineExecutionError):
    """Do not release a lease when the remote runner might still be executing."""


class AgentNotStartedError(PipelineExecutionError):
    """Connection setup or an explicit busy rejection proves no run was started."""


def _headers(url: str, allow_local: bool) -> dict[str, str]:
    endpoint = urlsplit(url)
    if endpoint.username or endpoint.password or endpoint.query or endpoint.fragment:
        raise PipelineExecutionError("Invalid agent worker URL", 503)
    if endpoint.scheme == "https" and endpoint.hostname:
        from google.auth.transport.requests import Request
        from google.oauth2.id_token import fetch_id_token

        return {"Authorization": f"Bearer {cast(Any, fetch_id_token)(Request(), url)}"}
    if allow_local and endpoint.scheme == "http" and endpoint.hostname == "127.0.0.1":
        return {}
    raise PipelineExecutionError("Agent worker requires authenticated HTTPS", 503)


class AgentRunner:
    def __init__(self, url: str, *, allow_local: bool = False) -> None:
        self.url = url.rstrip("/")
        self.allow_local = allow_local

    def preflight(self, provider: AgentProvider) -> dict[str, Any]:
        try:
            provider.configuration()
        except ValueError as exc:
            raise PipelineExecutionError(
                "Invalid agent provider configuration", 503
            ) from exc
        headers = _headers(self.url, self.allow_local)
        payload = json.loads(provider.model_dump_json())
        payload["api_key"] = provider.api_key.get_secret_value()
        try:
            response = httpx.post(
                f"{self.url}/preflight",
                json=payload,
                headers={
                    **headers,
                    "Content-Type": "application/json",
                },
                timeout=75,
                follow_redirects=False,
            )
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and payload.get("ready") is not True:
                diagnostic = payload.get("error")
                if isinstance(diagnostic, str) and diagnostic:
                    raise PipelineExecutionError(
                        "Agent provider preflight failed: "
                        + safe_error_text(
                            diagnostic, provider.api_key.get_secret_value()
                        )
                        + ". No attempt was consumed.",
                        503,
                    )
            if not isinstance(payload, dict) or payload.get("ready") is not True:
                raise ValueError("Provider smoke request did not complete")
            metadata = payload.get("metadata", {})
            return metadata if isinstance(metadata, dict) else {}
        except PipelineExecutionError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            # Do not expose the request body, credential, or remote auth diagnostics.
            if isinstance(exc, httpx.HTTPStatusError):
                reason = f"worker HTTP {exc.response.status_code}"
            elif isinstance(exc, httpx.TimeoutException):
                reason = "worker request timed out"
            elif isinstance(exc, httpx.HTTPError):
                reason = f"worker transport error ({type(exc).__name__})"
            else:
                reason = "worker returned an invalid or unsuccessful preflight response"
            raise PipelineExecutionError(
                f"Agent provider preflight failed ({reason}); "
                "check worker availability, provider "
                "configuration, credentials and model access. No attempt was consumed.",
                503,
            ) from exc

    def run(self, request: AgentRequest) -> AgentResult:
        headers = _headers(self.url, self.allow_local)
        # SecretStr intentionally masks model_dump_json; unwrap only at transport.
        payload = json.loads(request.model_dump_json())
        payload["provider"]["api_key"] = request.provider.api_key.get_secret_value()
        for dispatch in range(3):
            try:
                with httpx.stream(
                    "POST",
                    f"{self.url}/run",
                    json=payload,
                    headers=headers,
                    timeout=httpx.Timeout(request.timeout_seconds + 60, connect=5),
                    follow_redirects=False,
                ) as response:
                    if response.status_code == 409:
                        raise AgentNotStartedError("Worker is retiring", 503)
                    response.raise_for_status()
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > 24 * 1024 * 1024:
                            raise ValueError("Agent response exceeds limit")
                result = AgentResult.model_validate_json(body)
                if result.attempt_id != request.attempt_id:
                    raise ValueError("Agent response has the wrong attempt identity")
                return result
            except (
                httpx.ConnectError,
                httpx.ConnectTimeout,
                AgentNotStartedError,
            ) as exc:
                # A preflight instance exits after replying. Only retry known
                # pre-dispatch failures while a fresh instance is being started.
                if dispatch == 2:
                    raise AgentNotStartedError(
                        "Agent worker did not start the run; no attempt was consumed",
                        503,
                    ) from exc
                time.sleep(dispatch + 1)
            except (httpx.HTTPError, ValueError) as exc:
                raise AgentDispatchUncertainError(
                    "Agent result unavailable. The attempt remains reserved until its "
                    "lease expires so a replacement cannot overlap the bounded runner.",
                    503,
                ) from exc
        raise AssertionError("Unreachable dispatch state")
