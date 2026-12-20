"""Deployment health must include a connected worker, not just a live API."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
from types import ModuleType
from urllib.error import HTTPError
from urllib.request import Request

import pytest


@pytest.fixture
def smoke_deploy() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "smoke-deploy.py"
    spec = importlib.util.spec_from_file_location("smoke_deploy", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Response(io.BytesIO):
    status = 200

    def __init__(self, payload: dict[str, object]) -> None:
        super().__init__(json.dumps(payload).encode())


@pytest.mark.parametrize("capabilities", [{}, {"candidate_review": False}])
def test_healthy_api_without_worker_fails_smoke_check(
    monkeypatch: pytest.MonkeyPatch,
    smoke_deploy: ModuleType,
    capabilities: dict[str, object],
) -> None:
    calls = []

    def urlopen(url: str, **_: object) -> _Response:
        calls.append(url)
        return _Response({"status": "ok"} if url.endswith("/health") else capabilities)

    monkeypatch.setattr(smoke_deploy, "urlopen", urlopen)
    with pytest.raises(SystemExit, match="candidate_worker_enabled=true"):
        smoke_deploy.main("https://app.test", "https://worker.test")
    assert calls == ["https://app.test/health", "https://app.test/capabilities"]


@pytest.mark.parametrize("worker_status", [200, 403, 404, 422, 500])
def test_connected_worker_must_reject_anonymous_execution(
    monkeypatch: pytest.MonkeyPatch,
    smoke_deploy: ModuleType,
    worker_status: int,
) -> None:
    calls = []

    def urlopen(url: str | Request, **_: object) -> _Response:
        if isinstance(url, Request):
            calls.append(url.full_url)
            if worker_status != 200:
                raise HTTPError(
                    url.full_url, worker_status, "worker response", {}, None
                )
            return _Response({})
        calls.append(url)
        return _Response(
            {"status": "ok"} if url.endswith("/health") else {"candidate_review": True}
        )

    monkeypatch.setattr(smoke_deploy, "urlopen", urlopen)
    if worker_status == 403:
        smoke_deploy.main("https://app.test", "https://worker.test")
    else:
        with pytest.raises(SystemExit, match="Candidate worker"):
            smoke_deploy.main("https://app.test", "https://worker.test")
    assert calls[-1] == "https://worker.test/run"
