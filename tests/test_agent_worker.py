"""Exercise the real subprocess/collector boundary using a deterministic fake CLI."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest
from agent_runner import AgentProvider, AgentRequest
from agent_worker import _execute, _read_file, _run_opencode
from fastapi.testclient import TestClient
from pydantic import SecretStr


@pytest.fixture
def fake_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    binary = tmp_path / "opencode"
    binary.write_text(
        f"#!{sys.executable}\n"
        + """
import json
import os
import sys
from pathlib import Path
if '--version' in sys.argv:
    print('opencode fake-test-version')
    raise SystemExit(0)
assert 'APPLICATION_SECRET' not in os.environ
config = json.loads(Path('opencode.json').read_text())
assert config['providers']['openai']['models']['test-model']['modelID'] == 'test-model'
if Path('sources').exists():
    Path('pipeline.py').write_text('print("pipeline")\\n')
    Path('outputs/records.csv').write_text('record_id\\n1\\n')
    print(json.dumps({'type':'text', 'part':{'text':os.environ['OPENAI_API_KEY']}}))
print(json.dumps({'type':'step_finish', 'sessionID':'test-session',
    'part':{'reason':'tool-calls', 'tokens':{'input':10, 'output':5}}}))
print(json.dumps({'type':'step_finish', 'sessionID':'test-session',
    'part':{'reason':'stop', 'cost':0, 'tokens':{'input':20, 'output':7}}}))
"""
    )
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("APPLICATION_SECRET", "must-not-reach-agent")
    return binary


def _provider() -> AgentProvider:
    return AgentProvider(
        model="test-model",
        base_url="https://api.openai.com/v1",
        api_key=SecretStr("private-provider-key"),
    )


def _request() -> AgentRequest:
    return AgentRequest(
        attempt_id=uuid.uuid4(),
        provider=_provider(),
        mapping={"target_schema_json": {"tables": [{"name": "records"}]}},
        sources={f"{uuid.uuid4()}_data.csv": base64.b64encode(b"id\n1\n").decode()},
    )


def test_worker_collects_real_files_and_observed_usage(fake_cli: Path) -> None:
    request = _request()
    result = _execute(request)
    assert result.attempt_id == request.attempt_id
    assert result.status == "completed"
    assert result.script == 'print("pipeline")\n'
    assert base64.b64decode(result.outputs["records.csv"]) == b"record_id\n1\n"
    assert result.metadata["model_steps"] == 2
    assert result.metadata["session_id"] == "test-session"
    assert "cost" not in result.metadata["usage_records"][0]
    assert "private-provider-key" not in result.model_dump_json()
    assert "report.md" not in result.diagnostics
    assert "[REDACTED]" in result.diagnostics["events.jsonl"]


def test_pinned_cli_text_only_completion_is_successful(
    fake_cli: Path, tmp_path: Path
) -> None:
    # Real OpenCode 2.1.4 stdout captured against an offline mock provider:
    # successful requests can emit a completed text part without step_finish.
    event = {
        "type": "text",
        "timestamp": 1797859542703,
        "sessionID": "offline-session",
        "part": {
            "id": "offline-part",
            "sessionID": "offline-session",
            "messageID": "offline-message",
            "type": "text",
            "text": "OK",
            "time": {"start": 1797859542682, "end": 1797859542703},
        },
    }
    fake_cli.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "if '--version' in sys.argv: print('opencode v2.1.4')\n"
        f"else: print({json.dumps(event)!r})\n"
    )
    root = tmp_path / "run"
    root.mkdir()
    status, _, metadata = _run_opencode(root, _provider(), "Reply OK", 30)
    assert status == "completed"
    assert metadata["return_code"] == 0
    assert metadata["session_id"] == "offline-session"
    assert metadata["model_steps"] == 0  # Unobserved steps/usage aren't invented.
    assert "usage_records" not in metadata


@pytest.mark.parametrize(
    "ending", ["empty", "unfinished_text", "tool_use", "error", "malformed"]
)
def test_zero_exit_without_completed_response_is_not_success(
    fake_cli: Path, tmp_path: Path, ending: str
) -> None:
    text = {"type": "text", "part": {"text": "Working", "time": {"start": 1, "end": 2}}}
    events = {
        "empty": [],
        "unfinished_text": [
            {"type": "text", "part": {"text": "Working", "time": {"start": 1}}}
        ],
        "tool_use": [text, {"type": "tool_use"}],
        "error": [text, {"type": "error", "error": {"message": "rejected"}}],
        "malformed": [text, "invalid JSON"],
    }[ending]
    stdout = "\n".join(
        json.dumps(event) if isinstance(event, dict) else event for event in events
    )
    fake_cli.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "if '--version' in sys.argv: print('opencode v2.1.4')\n"
        f"else: print({stdout!r})\n"
    )
    root = tmp_path / "run"
    root.mkdir()
    status, _, metadata = _run_opencode(root, _provider(), "test", 30)
    assert status == "failed"
    assert metadata["return_code"] == 0


def test_collector_does_not_verify_output_against_schema(fake_cli: Path) -> None:
    fake_cli.write_text(
        fake_cli.read_text().replace("outputs/records.csv", "outputs/other_table.csv")
    )
    result = _execute(_request())
    assert result.status == "completed"
    assert "other_table.csv" in result.outputs


def test_worker_returns_missing_values_without_a_report(fake_cli: Path) -> None:
    fake_cli.write_text(
        fake_cli.read_text().replace("record_id\\n1\\n", "record_id,weight\\n1,\\n")
    )
    request = _request()
    request.mapping["target_schema_json"]["tables"][0]["columns"] = [
        {"name": "record_id", "required": True},
        {"name": "weight", "required": True},
    ]
    result = _execute(request)
    assert result.status == "completed"
    assert result.script
    assert base64.b64decode(result.outputs["records.csv"]) == b"record_id,weight\n1,\n"
    assert "report.md" not in result.diagnostics


@pytest.mark.parametrize("name", ["../escape.csv", "bare.csv", "a/../../escape.csv"])
def test_invalid_snapshot_names_never_reach_cli(name: str) -> None:
    request = _request()
    request.sources = {name: base64.b64encode(b"data").decode()}
    with pytest.raises(ValueError, match="Invalid source"):
        _execute(request)


def test_collector_rejects_symlinks_and_oversized_artifacts(tmp_path: Path) -> None:
    original = tmp_path / "original"
    original.write_bytes(b"oversized")
    link = tmp_path / "link"
    link.symlink_to(original)
    with pytest.raises(OSError):
        _read_file(link, 100)
    with pytest.raises(ValueError, match="oversized"):
        _read_file(original, 2)


def test_agent_error_event_is_not_success_even_with_zero_exit(
    fake_cli: Path, tmp_path: Path
) -> None:
    fake_cli.write_text(
        f"#!{sys.executable}\nimport json\nimport sys\n"
        "if '--version' in sys.argv: print('fake')\n"
        "else: print(json.dumps({'type':'error',"
        "'error':{'message':'model unavailable'}}))\n"
    )
    root = tmp_path / "run"
    root.mkdir()
    status, diagnostics, metadata = _run_opencode(root, _provider(), "test", 30)
    assert status == "failed"
    assert metadata["return_code"] == 0
    assert "model unavailable" in diagnostics["events.jsonl"]


def test_timeout_stops_cli_before_returning(fake_cli: Path, tmp_path: Path) -> None:
    fake_cli.write_text(
        f"#!{sys.executable}\nimport sys\nimport time\n"
        "if '--version' in sys.argv: print('fake')\nelse: time.sleep(60)\n"
    )
    root = tmp_path / "run"
    root.mkdir()
    status, _, metadata = _run_opencode(root, _provider(), "test", 1)
    assert status == "timed_out"
    assert metadata["return_code"] < 0


def test_preflight_then_run_exits_only_after_returning_artifacts(
    fake_cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agent_worker

    exited = []
    monkeypatch.setenv("AGENT_WORKER", "true")
    monkeypatch.setattr(agent_worker, "_busy", threading.Lock())
    monkeypatch.setattr(agent_worker, "_exit_worker", lambda: exited.append(True))
    payload = json.loads(_provider().model_dump_json())
    payload["api_key"] = "private-provider-key"
    with TestClient(agent_worker.app) as client:
        result = client.post("/preflight", json=payload).json()
        assert result["ready"] is True
        assert result["metadata"]["model_steps"] == 2
        assert exited == []
        request = _request()
        run_payload = json.loads(request.model_dump_json())
        run_payload["provider"]["api_key"] = "private-provider-key"
        response = client.post("/run", json=run_payload)
        assert response.status_code == 200
        result = response.json()
        assert result["status"] == "completed"
        assert result["attempt_id"] == str(request.attempt_id)
        assert result["script"]
        assert base64.b64decode(result["outputs"]["records.csv"]) == b"record_id\n1\n"
        assert exited == [True]
        assert client.post("/run", json=run_payload).status_code == 409
        assert client.post("/preflight", json=payload).status_code == 409


def test_preflight_refuses_overlap_without_releasing_another_requests_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_worker

    lock = threading.Lock()
    lock.acquire()
    monkeypatch.setenv("AGENT_WORKER", "true")
    monkeypatch.setattr(agent_worker, "_busy", lock)
    payload = json.loads(_provider().model_dump_json())
    payload["api_key"] = "private-provider-key"
    with TestClient(agent_worker.app) as client:
        assert client.post("/preflight", json=payload).status_code == 409
        assert lock.locked()


@pytest.mark.parametrize("execution_fails", [False, True])
def test_run_route_serializes_uuid_and_exits_on_success_or_failure(
    fake_cli: Path, monkeypatch: pytest.MonkeyPatch, execution_fails: bool
) -> None:
    import agent_worker

    exited = []
    monkeypatch.setenv("AGENT_WORKER", "true")
    monkeypatch.setattr(agent_worker, "_busy", threading.Lock())
    monkeypatch.setattr(agent_worker, "_exit_worker", lambda: exited.append(True))
    if execution_fails:

        def fail(request: AgentRequest) -> None:
            raise RuntimeError("private-provider-key must not leak")

        monkeypatch.setattr(agent_worker, "_execute", fail)
    request = _request()
    payload = json.loads(request.model_dump_json())
    payload["provider"]["api_key"] = "private-provider-key"
    with TestClient(agent_worker.app) as client:
        response = client.post("/run", json=payload)
        assert response.status_code == 200
        result = response.json()
        assert result["attempt_id"] == str(request.attempt_id)
        assert result["status"] == ("failed" if execution_fails else "completed")
        assert "private-provider-key" not in response.text
        assert exited == [True]
        assert client.post("/run", json=payload).status_code == 409


def test_worker_kills_remaining_child_processes(fake_cli: Path, tmp_path: Path) -> None:
    fake_cli.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys, time\nfrom pathlib import Path\n"
        "if '--version' in sys.argv: print('fake'); raise SystemExit(0)\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(60)'])\n"
        "Path('child.pid').write_text(str(child.pid))\ntime.sleep(60)\n"
    )
    root = tmp_path / "run"
    root.mkdir()
    status, _, _ = _run_opencode(root, _provider(), "test", 1)
    assert status == "timed_out"
    process = Path(f"/proc/{(root / 'child.pid').read_text()}/stat")
    # A killed orphan may remain a zombie briefly until the system init reaps it.
    assert not process.exists() or process.read_text().split()[2] == "Z"


@pytest.mark.parametrize("status", ["failed", "timed_out"])
def test_preflight_failure_is_logged_and_returned_with_redacted_diagnostics(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: str
) -> None:
    import agent_worker
    from pipeline_diagnostics import LOGGER

    secret = "private-provider-key"
    events = "\n".join(
        [
            "malformed event",
            json.dumps(
                {
                    "type": "error",
                    "error": {
                        "type": "provider.no-route",
                        "message": f"Model unavailable {secret}",
                    },
                }
            ),
        ]
    )
    monkeypatch.setenv("AGENT_WORKER", "true")
    monkeypatch.setattr(agent_worker, "_busy", threading.Lock())
    monkeypatch.setattr(agent_worker, "_exit_worker", lambda: None)
    monkeypatch.setattr(LOGGER, "handlers", [caplog.handler])
    monkeypatch.setattr(
        agent_worker,
        "_run_opencode",
        lambda *args: (
            status,
            {"events.jsonl": events, "runner.log": f"Bearer {secret}"},
            {"return_code": -9},
        ),
    )
    payload = json.loads(_provider().model_dump_json())
    payload["api_key"] = secret
    with TestClient(agent_worker.app) as client:
        response = client.post("/preflight", json=payload)
    assert response.status_code == 200
    result = response.json()
    assert result["ready"] is False
    assert status in result["error"]
    assert "provider.no-route" in result["error"]
    assert "CLI exit code: -9" in result["error"]
    assert secret not in response.text
    assert secret not in caplog.text
    assert "agent_preflight_failed" in caplog.text
    assert "[REDACTED]" in result["error"]
    assert not agent_worker._busy.locked()


@pytest.mark.parametrize("failure", ["startup_error", "startup_timeout"])
def test_preflight_setup_failure_preserves_safe_cli_diagnostics(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import agent_worker

    def run(*args: object) -> None:
        if failure == "startup_error":
            raise subprocess.CalledProcessError(
                1,
                ["opencode", "--version"],
                stderr="Cannot initialize CLI private-provider-key",
            )
        raise subprocess.TimeoutExpired(["opencode", "--version"], 10)

    monkeypatch.setenv("AGENT_WORKER", "true")
    monkeypatch.setattr(agent_worker, "_busy", threading.Lock())
    monkeypatch.setattr(agent_worker, "_exit_worker", lambda: None)
    monkeypatch.setattr(agent_worker, "_run_opencode", run)
    payload = json.loads(_provider().model_dump_json())
    payload["api_key"] = "private-provider-key"
    with TestClient(agent_worker.app) as client:
        result = client.post("/preflight", json=payload).json()
    assert result["ready"] is False
    assert "private-provider-key" not in result["error"]
    assert not agent_worker._busy.locked()
    assert (
        "Cannot initialize CLI" in result["error"]
        if failure == "startup_error"
        else "exceeded 10 seconds" in result["error"]
    )
