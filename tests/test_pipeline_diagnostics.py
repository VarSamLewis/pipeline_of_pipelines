"""Stage-aware failures explain what broke without leaking secrets or rows."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from pipeline_diagnostics import (
    LOGGER,
    candidate_execution_error,
    failure_details,
    log_failure,
    runtime_error_feedback,
    safe_worker_error,
    syntax_error_feedback,
)


def test_provider_errors_keep_detail_but_redact_credentials() -> None:
    details = failure_details(
        "model_generation",
        RuntimeError(
            "Provider rejected org-secret. Authorization: Bearer abc123. "
            "https://provider.test?api_key=private-token"
        ),
        "org-secret",
    )
    assert details["http_status"] == 502
    assert details["worker_requested"] is False
    assert "Provider rejected" in details["diagnostic"]
    for secret in ("org-secret", "abc123", "private-token"):
        assert secret not in details["diagnostic"]


def test_worker_stderr_and_csv_rows_are_not_logged() -> None:
    from adaptive_pipeline import PreviewExecutionError

    error = PreviewExecutionError("sensitive row: Alice,12345", "ComputeError")
    worker = failure_details("worker_execution", error)
    output = failure_details("output_validation", RuntimeError("Alice,12345"))
    assert worker["error_type"] == "ComputeError"
    assert worker["worker_requested"] is True
    assert "Alice" not in str(worker)
    assert "Alice" not in str(output)


def test_provider_timeout_has_gateway_timeout_status() -> None:
    details = failure_details("model_generation", TimeoutError("Provider timed out"))
    assert details["http_status"] == 504


def test_syntax_feedback_is_bounded_and_redacted_but_logs_omit_code() -> None:
    script = "# org-secret\n" + "# context\n" * 22 + "def broken(:\n    pass\n"
    with pytest.raises(SyntaxError) as raised:
        compile(script, "pipeline.py", "exec")
    error = raised.value
    feedback = syntax_error_feedback(error, script, "org-secret")
    assert "line 24, column 12" in feedback
    assert "24: def broken(:" in feedback
    assert "1: " not in feedback
    assert "org-secret" not in feedback
    assert len(feedback) < 2000
    details = failure_details("script_validation", error)
    assert details["syntax_error"]["line"] == 24
    assert details["syntax_error"]["column"] == 12
    assert "def broken" not in str(details)


def test_syntax_feedback_redacts_secrets_in_nearby_code() -> None:
    script = "token = 'org-secret'\ndef broken(:\n    pass\n"
    with pytest.raises(SyntaxError) as raised:
        compile(script, "pipeline.py", "exec")
    feedback = syntax_error_feedback(raised.value, script, "org-secret")
    assert "org-secret" not in feedback
    assert "[REDACTED]" in feedback


def test_runtime_feedback_uses_structured_locations_not_private_stderr() -> None:
    from adaptive_pipeline import PreviewExecutionError
    from sandbox_worker import CandidateResult

    result = CandidateResult(
        passed=False,
        failure_type="KeyError",
        failure_message="'Alice,12345'",
        error="Traceback with private row Alice,12345",
        script_line=2,
        execution_phase="execution",
        return_code=1,
    )
    script = "# generated draft\nvalue = frame['missing']\n"
    feedback = runtime_error_feedback(result, script)
    assert '"line": 2' in feedback
    assert '"phase": "execution"' in feedback
    assert "2: value = frame['missing']" in feedback
    assert "Alice" not in feedback
    assert "Traceback" not in feedback
    details = failure_details(
        "worker_execution",
        PreviewExecutionError(result.error or "", "KeyError", result),
    )
    assert details["worker_error"]["line"] == 2
    assert "Alice" not in str(details)


def test_known_safe_python_runtime_message_is_preserved() -> None:
    from sandbox_worker import CandidateResult

    result = CandidateResult(
        passed=False,
        failure_type="TypeError",
        failure_message="'Expr' object is not subscriptable",
        script_line=25,
        execution_phase="execution",
    )
    assert safe_worker_error(result)["message"] == "'Expr' object is not subscriptable"


def test_missing_file_feedback_shows_caller_and_manifest_guidance() -> None:
    from sandbox_worker import CandidateResult

    result = CandidateResult(
        passed=False,
        failure_type="FileNotFoundError",
        failure_message="private source path with sensitive-data.csv",
        script_line=2,
        script_frames=[5, 2],
        execution_phase="execution",
    )
    script = (
        "def read(path):\n    return open(path)\n\n"
        "def main():\n    read('invented.csv')\n"
    )
    feedback = runtime_error_feedback(result, script)
    assert "runtime_source_manifest.runtime_filename" in feedback
    assert "5:     read('invented.csv')" in feedback
    assert "2:     return open(path)" in feedback
    assert "sensitive-data.csv" not in feedback


def test_database_parameters_are_not_logged() -> None:
    details = failure_details("candidate_recording", RuntimeError("SQL: Alice,12345"))
    assert details["http_status"] == 500
    assert "Alice" not in str(details)


@pytest.mark.parametrize(
    "stage, expected_status, expected_text",
    [
        ("model_generation", 502, "provider credentials"),
        ("script_validation", 422, "before any script reached the worker"),
        ("script_storage", 503, "changing the model will not fix this"),
        ("worker_execution", 422, "worker could not complete"),
        ("output_validation", 422, "did not pass output checks"),
    ],
)
def test_failure_summary_identifies_stage_and_reference(
    stage: str,
    expected_status: int,
    expected_text: str,
) -> None:
    candidate = SimpleNamespace(
        id=uuid.uuid4(),
        mapping_spec_id=uuid.uuid4(),
        attempt=3,
        result=failure_details(stage, ValueError("test failure")),
    )
    error = candidate_execution_error(candidate)
    assert error.status_code == expected_status
    assert expected_text in str(error)
    assert str(candidate.id) in str(error)
    assert str(candidate.mapping_spec_id) in str(error)


def test_old_attempts_do_not_invent_a_failure_stage() -> None:
    candidate = SimpleNamespace(
        id=uuid.uuid4(),
        mapping_spec_id=uuid.uuid4(),
        attempt=3,
        result={"error": "sensitive historic stderr"},
    )
    message = str(candidate_execution_error(candidate))
    assert "unrecorded stage" in message
    assert "sensitive historic stderr" not in message


def test_failure_log_is_structured_and_searchable(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(LOGGER, "handlers", [caplog.handler])
    mapping_id, candidate_id = uuid.uuid4(), uuid.uuid4()
    log_failure(
        "pipeline_candidate_failed",
        mapping_spec_id=mapping_id,
        candidate_id=candidate_id,
        attempt=1,
        **failure_details(
            "script_validation", ValueError("Script proposal has no Python code")
        ),
    )
    record = json.loads(caplog.records[-1].message)
    assert record["severity"] == "ERROR"
    assert record["mapping_spec_id"] == str(mapping_id)
    assert record["candidate_id"] == str(candidate_id)
    assert record["stage"] == "script_validation"
    assert record["diagnostic"] == "Script proposal has no Python code"
