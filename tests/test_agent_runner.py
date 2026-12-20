"""OpenCode transport never persists credentials or guesses success on disconnect."""

from __future__ import annotations

import json
import uuid
from contextlib import nullcontext

import httpx
import pytest
from agent_runner import (
    AgentDispatchUncertainError,
    AgentNotStartedError,
    AgentProvider,
    AgentRequest,
    AgentResult,
    AgentRunner,
)
from pipeline_diagnostics import PipelineExecutionError
from pydantic import SecretStr


def _provider() -> AgentProvider:
    return AgentProvider(
        model="openai/gpt-test",
        base_url="https://api.openai.com/v1",
        api_key=SecretStr("test-private-credential"),
    )


def test_provider_explicitly_registers_native_runtime_and_upstream_model() -> None:
    provider = _provider()
    config = provider.configuration()
    assert config["model"] == "openai/gpt-test"
    assert config["providers"]["openai"]["models"]["gpt-test"]["modelID"] == "gpt-test"
    assert config["providers"]["openai"]["package"] == "@opencode/ai/providers/openai"
    assert "test-private-credential" not in json.dumps(config)
    assert "test-private-credential" not in repr(provider)
    assert "test-private-credential" not in provider.model_dump_json()
    provider.runtime = "openai-compatible"
    assert provider.configuration()["providers"]["openai"]["package"].endswith(
        "/openai-compatible"
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://api.example/v1",
        "https://user:password@api.example/v1",
        "https://api.example/v1?api_key=secret",
        "https://api.example/v1#secret",
    ],
)
def test_invalid_provider_endpoint_rejected_before_network(endpoint: str) -> None:
    provider = _provider()
    provider.base_url = endpoint
    with pytest.raises(ValueError, match="HTTPS"):
        provider.configuration()


def test_preflight_unwraps_secret_only_for_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def post(url: str, **kwargs: object) -> httpx.Response:
        assert kwargs["json"]["api_key"] == "test-private-credential"
        assert kwargs["follow_redirects"] is False
        return httpx.Response(
            200, json={"ready": True}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx, "post", post)
    AgentRunner("http://127.0.0.1:9000", allow_local=True).preflight(_provider())


def test_failed_preflight_has_no_secret_in_public_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def post(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200, json={"ready": False}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(
        PipelineExecutionError, match="No attempt was consumed"
    ) as error:
        AgentRunner("http://127.0.0.1:9000", allow_local=True).preflight(_provider())
    assert "test-private-credential" not in str(error.value)


def test_plain_http_requires_explicit_local_bypass() -> None:
    with pytest.raises(PipelineExecutionError, match="authenticated HTTPS"):
        AgentRunner("http://127.0.0.1:9000").preflight(_provider())


def test_preflight_reports_worker_reason_with_credentials_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def post(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ready": False, "error": "Model rejected test-private-credential"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(PipelineExecutionError, match="Model rejected") as error:
        AgentRunner("http://127.0.0.1:9000", allow_local=True).preflight(_provider())
    assert "test-private-credential" not in str(error.value)
    assert "[REDACTED]" in str(error.value)


@pytest.mark.parametrize("failure", ["http", "timeout", "invalid_response"])
def test_preflight_distinguishes_transport_from_model_failure(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    def post(url: str, **kwargs: object) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout("private credential in original exception")
        return httpx.Response(
            403 if failure == "http" else 200,
            text="private response body",
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(PipelineExecutionError) as error:
        AgentRunner("http://127.0.0.1:9000", allow_local=True).preflight(_provider())
    expected = {
        "http": "worker HTTP 403",
        "timeout": "worker request timed out",
        "invalid_response": "invalid or unsuccessful preflight response",
    }
    assert expected[failure] in str(error.value)
    assert "private" not in str(error.value)


@pytest.mark.parametrize("wrong_identity", [False, True])
def test_run_checks_attempt_identity(
    monkeypatch: pytest.MonkeyPatch, wrong_identity: bool
) -> None:
    attempt = uuid.uuid4()
    expected = AgentResult(
        attempt_id=uuid.uuid4() if wrong_identity else attempt, status="completed"
    )

    def stream(method: str, url: str, **kwargs: object) -> object:
        assert kwargs["json"]["provider"]["api_key"] == "test-private-credential"
        return nullcontext(
            httpx.Response(
                200,
                json=expected.model_dump(mode="json"),
                request=httpx.Request(method, url),
            )
        )

    monkeypatch.setattr(httpx, "stream", stream)
    runner = AgentRunner("http://127.0.0.1:9000", allow_local=True)
    request = AgentRequest(
        attempt_id=attempt, provider=_provider(), mapping={}, sources={}
    )
    if wrong_identity:
        with pytest.raises(AgentDispatchUncertainError):
            runner.run(request)
    else:
        assert runner.run(request).attempt_id == attempt


def test_lost_run_response_keeps_dispatch_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def stream(*args: object, **kwargs: object) -> None:
        raise httpx.ReadTimeout("request interrupted")

    monkeypatch.setattr(httpx, "stream", stream)
    with pytest.raises(AgentDispatchUncertainError, match="remains reserved"):
        AgentRunner("http://127.0.0.1:9000", allow_local=True).run(
            AgentRequest(
                attempt_id=uuid.uuid4(), provider=_provider(), mapping={}, sources={}
            )
        )


def test_busy_worker_dispatch_is_retried_without_model_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_runner

    attempt = uuid.uuid4()
    calls = []

    def stream(method: str, url: str, **kwargs: object) -> object:
        calls.append(url)
        result = AgentResult(attempt_id=attempt, status="completed")
        return nullcontext(
            httpx.Response(
                409 if len(calls) == 1 else 200,
                json=result.model_dump(mode="json"),
                request=httpx.Request(method, url),
            )
        )

    monkeypatch.setattr(httpx, "stream", stream)
    monkeypatch.setattr(agent_runner.time, "sleep", lambda _: None)
    result = AgentRunner("http://127.0.0.1:9000", allow_local=True).run(
        AgentRequest(attempt_id=attempt, provider=_provider(), mapping={}, sources={})
    )
    assert result.attempt_id == attempt
    assert len(calls) == 2


def test_confirmed_connection_failure_is_not_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_runner

    def stream(*args: object, **kwargs: object) -> None:
        raise httpx.ConnectError("not connected")

    monkeypatch.setattr(httpx, "stream", stream)
    monkeypatch.setattr(agent_runner.time, "sleep", lambda _: None)
    with pytest.raises(AgentNotStartedError, match="no attempt was consumed"):
        AgentRunner("http://127.0.0.1:9000", allow_local=True).run(
            AgentRequest(
                attempt_id=uuid.uuid4(), provider=_provider(), mapping={}, sources={}
            )
        )


def test_misplaced_credential_is_rejected_as_model_without_echoing_it() -> None:
    provider = _provider()
    provider.model = provider.api_key.get_secret_value()
    with pytest.raises(PipelineExecutionError, match="Invalid agent provider") as error:
        AgentRunner("http://127.0.0.1:9000", allow_local=True).preflight(provider)
    assert provider.model not in str(error.value)
