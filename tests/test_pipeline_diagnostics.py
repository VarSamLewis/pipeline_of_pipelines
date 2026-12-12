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
