"""Reviewable candidate previews never silently exceed their execution budget."""

from __future__ import annotations

import base64
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

_SCRIPT = """\
import argparse
from pathlib import Path
import polars as pl

parser = argparse.ArgumentParser()
parser.add_argument('--source-folder', type=Path)
parser.add_argument('--output-folder', type=Path)
args = parser.parse_args()
source = next(args.source_folder.glob('*_data.csv'))
frame = pl.read_csv(source).rename({'id': 'record_id', 'name': 'full_name'})
frame.select('record_id', 'full_name', 'score').write_csv(
    args.output_folder / 'records.csv'
)
"""


def _enable_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    import adaptive_pipeline
    from config import get_settings

    monkeypatch.setattr(
        adaptive_pipeline,
        "get_settings",
        lambda: replace(get_settings(), candidate_worker_url="http://127.0.0.1:8001"),
    )


def _approved_spec(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
) -> str:
    """Create an approved mapping spec with an organization key configured."""
    from byok import save_organization_api_key
    from db_ops import get_session

    with get_session() as session:
        save_organization_api_key(
            session,
            uuid.UUID(registered_client["organization_id"]),
            "test-byok-key",
            "https://api.openai.com/v1",
        )
    spec = client.post(
        f"/clients/{registered_client['id']}/mapping-specs",
        json={
            "source_raw_file_ids": ingested_batch["raw_file_ids"],
            "target_schema": client_with_schema["schema"],
        },
    )
    assert spec.status_code == 200, spec.text
    spec_id = spec.json()["id"]
    assert client.post(f"/mapping-specs/{spec_id}/propose").status_code == 200
    assert (
        client.post(
            f"/mapping-specs/{spec_id}/approve", json={"reviewer": "tester"}
        ).status_code
        == 200
    )
    mapping_page = client.get(f"/mapping/{spec_id}")
    assert mapping_page.status_code == 200, mapping_page.text
    assert "Approve mapping and run" in mapping_page.text
    assert "Prepare candidate" not in mapping_page.text
    return spec_id


def _execution_runs(spec_id: str) -> list:
    from db_ops import get_session
    from models import ExecutionRun

    with get_session() as session:
        return list(
            session.exec(
                select(ExecutionRun).where(
                    ExecutionRun.mapping_spec_id == uuid.UUID(spec_id)
                )
            ).all()
        )


def test_only_complete_scripts_are_accepted() -> None:
    from codegen import validate_script_proposal

    with pytest.raises(ValueError, match="Only complete Python script"):
        validate_script_proposal({"mode": "plan", "overrides": []})
    assert validate_script_proposal({"script": _SCRIPT}) == _SCRIPT


def test_revision_metadata_does_not_invalidate_retained_candidate_hashes() -> None:
    from adaptive_pipeline import _mapping_hash

    legacy = {"id": str(uuid.uuid4()), "columns": [{"transformation_logic": "direct"}]}
    projected = {**legacy, "parent_mapping_spec_id": None, "root_mapping_spec_id": None}
    assert _mapping_hash(projected) == _mapping_hash(legacy)
    assert _mapping_hash({**projected, "columns": []}) != _mapping_hash(legacy)


def test_approved_mapping_requires_an_independent_revision(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
) -> None:
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    original = client.get(f"/mapping-specs/{spec_id}").json()
    column_id = original["columns"][0]["id"]
    edited = client.patch(
        f"/mapping-specs/{spec_id}/columns/{column_id}",
        json={"transformation_logic": "unreviewed"},
    )
    assert edited.status_code == 409
    edited = client.post(
        f"/mapping/{spec_id}/columns/{column_id}",
        data={"transformation_logic": "unreviewed"},
    )
    assert edited.status_code == 422
    assert client.post(f"/mapping-specs/{spec_id}/propose").status_code == 404
    revision = client.post(f"/mapping-specs/{spec_id}/revisions").json()
    assert revision["version"] == original["version"] + 1
    assert revision["status"] == "draft"
    assert revision["approved_by"] is None
    assert revision["parent_mapping_spec_id"] == spec_id
    assert revision["target_schema_json"] == original["target_schema_json"]
    assert revision["source_raw_file_ids"] == original["source_raw_file_ids"]
    for before, after in zip(original["columns"], revision["columns"], strict=True):
        assert before["id"] != after["id"]
        assert {k: v for k, v in before.items() if k != "id"} == {
            k: v for k, v in after.items() if k != "id"
        }
    revision_id = revision["id"]
    assert (
        client.patch(
            f"/mapping-specs/{revision_id}/columns/{revision['columns'][0]['id']}",
            json={"transformation_logic": "new draft"},
        ).status_code
        == 200
    )
    assert client.get(f"/mapping-specs/{spec_id}").json() == original
    from adaptive_pipeline import _reserve_attempt

    with pytest.raises(ValueError, match="Approve the mapping"):
        _reserve_attempt(uuid.UUID(revision_id))


def test_concurrent_revisions_allocate_unique_family_versions(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from workflow import create_mapping_revision

    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        revisions = list(
            executor.map(create_mapping_revision, [uuid.UUID(spec_id)] * 2)
        )
    assert {revision["version"] for revision in revisions} == {2, 3}
    descendant = create_mapping_revision(uuid.UUID(revisions[0]["id"]))
    assert descendant["version"] == 4
    assert descendant["root_mapping_spec_id"] == spec_id


@pytest.mark.parametrize("route", ["/mapping/{}/confirm", "/mapping-specs/{}/execute"])
@pytest.mark.parametrize(
    "stage, status, diagnostic",
    [
        ("model_generation", 502, "Provider rejected request"),
        ("script_validation", 422, "Script proposal has no Python code"),
        ("script_storage", 503, "Blob storage denied"),
    ],
)
def test_pre_execution_failure_reports_stage_status_and_logs(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    route: str,
    stage: str,
    status: int,
    diagnostic: str,
) -> None:
    import json

    import adaptive_pipeline
    from pipeline_diagnostics import LOGGER

    _enable_worker(monkeypatch)
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    monkeypatch.setattr(LOGGER, "handlers", [caplog.handler])

    def propose(*_args: object, **_kwargs: object) -> dict:
        if stage == "model_generation":
            raise RuntimeError("Provider rejected request for test-byok-key")
        return {} if stage == "script_validation" else {"script": _SCRIPT}

    def storage_denied(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("Blob storage denied")

    def no_worker(*_args: object, **_kwargs: object) -> None:
        pytest.fail("No generated script should reach the worker")

    monkeypatch.setattr(adaptive_pipeline, "call_mapping_llm", propose)
    if stage == "script_storage":
        from types import SimpleNamespace

        monkeypatch.setattr(
            adaptive_pipeline,
            "get_artifact_store",
            lambda: SimpleNamespace(write_artifact=storage_denied),
        )
    monkeypatch.setattr(adaptive_pipeline, "_request_preview", no_worker)
    response = client.post(route.format(spec_id), headers={"HX-Request": "true"})
    assert response.status_code == status, response.text
    assert "before any script reached the worker" in response.text
    assert diagnostic in response.text
    assert "test-byok-key" not in response.text
    if route.startswith("/mapping/"):
        assert response.headers["X-Pipeline-Error"] == "true"
    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "pipeline.execution"
    ]
    failures = [
        event for event in events if event["message"] == "pipeline_candidate_failed"
    ]
    expected_attempts = [1, 2] if stage == "script_storage" else [1, 2, 3]
    assert [event["attempt"] for event in failures] == expected_attempts
    assert all(event["stage"] == stage for event in failures)
    assert all(event["worker_requested"] is False for event in failures)
    assert "test-byok-key" not in str(events)
    # A repeated click reports the retained failure without consuming new attempts.
    repeated = client.post(route.format(spec_id))
    assert repeated.status_code == status
    assert "before any script reached the worker" in repeated.text


@pytest.mark.parametrize("status", [422, 500, 502, 503, 504])
def test_mapping_error_http_status_is_preserved_in_audit_logs(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
) -> None:
    import json

    from pipeline_diagnostics import PipelineExecutionError
    from request_audit import REQUEST_AUDIT_LOGGER
    from routers import web as ui

    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    monkeypatch.setattr(REQUEST_AUDIT_LOGGER, "handlers", [caplog.handler])

    def fail(*_args: object, **_kwargs: object) -> None:
        raise PipelineExecutionError(
            "Actionable pipeline failure\n" + "context\n" * 400 + "FINAL ERROR DETAIL",
            status,
        )

    monkeypatch.setattr(ui, "execute_candidate", fail)
    response = client.post(f"/mapping/{spec_id}/confirm")
    assert response.status_code == status
    assert response.headers["X-Pipeline-Error"] == "true"
    assert "Actionable pipeline failure" in response.text
    assert "FINAL ERROR DETAIL" in response.text
    audit = json.loads(caplog.records[-1].message)
    assert audit["status_code"] == status


def test_worker_rejects_unconfigured_and_unsafe_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sandbox_worker

    monkeypatch.setattr(sandbox_worker, "_exit_worker", lambda: None)
    app = sandbox_worker.app

    worker = TestClient(app)
    monkeypatch.delenv("SANDBOX_WORKER", raising=False)
    assert (
        worker.post(
            "/execute", json={"script": "pass", "mapping": {}, "sources": {}}
        ).status_code
        == 503
    )
    monkeypatch.setenv("SANDBOX_WORKER", "true")
    assert (
        worker.post(
            "/execute",
            json={"script": "pass", "mapping": {}, "sources": {"../bad": "YQ=="}},
        ).status_code
        == 422
    )


def test_worker_exits_after_a_completed_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sandbox_worker

    exits: list[bool] = []
    monkeypatch.setattr(sandbox_worker, "_exit_worker", lambda: exits.append(True))
    monkeypatch.setenv("SANDBOX_WORKER", "true")
    response = TestClient(sandbox_worker.app).post(
        "/execute",
        json={
            "script": "raise RuntimeError('failed')",
            "mapping": {},
            "sources": {f"{uuid.uuid4()}_input.csv": "aWQKMQo="},
        },
    )
    assert response.status_code == 200
    assert response.json()["passed"] is False
    assert exits == [True]


def test_worker_executes_without_inherited_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sandbox_worker

    monkeypatch.setattr(sandbox_worker, "_exit_worker", lambda: None)
    app = sandbox_worker.app

    monkeypatch.setenv("SANDBOX_WORKER", "true")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "do-not-inherit")
    monkeypatch.setenv("OPENAI_API_KEY", "do-not-inherit")
    script = """\
import os
from pathlib import Path
assert 'BYOK_ENCRYPTION_KEY' not in os.environ
assert 'OPENAI_API_KEY' not in os.environ
destination = Path(os.sys.argv[os.sys.argv.index('--output-folder') + 1])
(destination / 'records.csv').write_text('record_id\\n1\\n')
"""
    response = TestClient(app).post(
        "/execute",
        json={
            "script": script,
            "mapping": {},
            "sources": {
                f"{uuid.uuid4()}_input.csv": base64.b64encode(b"id\n1\n").decode()
            },
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["passed"] is True
    assert (
        base64.b64decode(response.json()["outputs"]["records.csv"]) == b"record_id\n1\n"
    )
    failure = TestClient(app).post(
        "/execute",
        json={
            "script": "raise KeyError('sensitive row')",
            "mapping": {},
            "sources": {f"{uuid.uuid4()}_input.csv": "aWQKMQo="},
        },
    )
    assert failure.json()["passed"] is False
    assert failure.json()["failure_type"] == "KeyError"
    assert failure.json()["failure_message"] == "'sensitive row'"
    assert failure.json()["script_line"] == 1
    assert failure.json()["execution_phase"] == "execution"
    assert failure.json()["return_code"] == 1


def test_worker_setup_error_preserves_actual_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sandbox_worker

    def failed_setup(*_args: object) -> None:
        raise OSError("Temporary worker storage unavailable")

    monkeypatch.setattr(sandbox_worker, "_execute", failed_setup)
    monkeypatch.setattr(sandbox_worker, "_exit_worker", lambda: None)
    response = TestClient(sandbox_worker.app).post(
        "/execute",
        json={"script": "pass", "mapping": {}, "sources": {}},
    )
    result = response.json()
    assert result["failure_type"] == "OSError"
    assert result["failure_message"] == "Temporary worker storage unavailable"
    assert "Traceback" in result["error"]
    assert result["execution_phase"] == "worker_setup"


def test_worker_preserves_full_multiline_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_worker import CandidateRequest, _execute

    # _execute is a worker-only entry point; this test runs synthetic code only.
    monkeypatch.setenv("SANDBOX_WORKER", "true")
    message = "first line\n" + "context\n" * 1000 + "FINAL ERROR DETAIL"
    result = _execute(
        CandidateRequest(
            script=f"raise RuntimeError({message!r})",
            mapping={},
            sources={
                f"{uuid.uuid4()}_input.csv": base64.b64encode(b"id\n1\n").decode()
            },
        )
    )
    assert result.failure_type == "RuntimeError"
    assert result.failure_message == message
    assert result.error is not None and "Traceback" in result.error
    assert "FINAL ERROR DETAIL" in result.error


def test_runtime_manifest_repairs_missing_file_and_publishes(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import adaptive_pipeline
    from sandbox_worker import CandidateRequest, CandidateResult, _execute

    _enable_worker(monkeypatch)
    monkeypatch.setenv("SANDBOX_WORKER", "true")
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    broken = _SCRIPT.replace(
        "next(args.source_folder.glob('*_data.csv'))", "args.source_folder / 'data.csv'"
    )
    repaired = _SCRIPT.replace(
        "import argparse", "import argparse\nimport json"
    ).replace(
        "next(args.source_folder.glob('*_data.csv'))",
        "args.source_folder / json.loads(Path(__file__).with_name('mapping.json')"
        ".read_text())['runtime_source_manifest'][0]['runtime_filename']",
    )
    prompts = []
    previews = []
    filenames = []

    def propose(messages: list[dict[str, str]], **_kwargs: object) -> dict:
        prompts.append(messages[-1]["content"])
        assert "runtime_source_manifest" in prompts[-1]
        if len(prompts) == 2:
            assert "FileNotFoundError" in prompts[-1]
            assert "data.csv" in prompts[-1]
            assert "Full worker error / traceback:" in prompts[-1]
        return {"script": broken if len(prompts) == 1 else repaired}

    def preview(script: str, mapping: dict, sources: dict) -> CandidateResult:
        manifest_names = [
            item["runtime_filename"] for item in mapping["runtime_source_manifest"]
        ]
        assert manifest_names == sorted(sources)
        filenames[:] = manifest_names
        result = _execute(
            CandidateRequest(script=script, mapping=mapping, sources=sources)
        )
        previews.append(result)
        return result

    monkeypatch.setattr(adaptive_pipeline, "call_mapping_llm", propose)
    monkeypatch.setattr(adaptive_pipeline, "_request_preview", preview)
    response = client.post(f"/mapping-specs/{spec_id}/execute")
    assert response.status_code == 200, response.text
    assert len(previews) == 2
    assert previews[0].failure_type == "FileNotFoundError"
    assert previews[1].passed
    assert "Alice" in client.get(f"/output-folders/{spec_id}/results.csv").text
    published = client.get(f"/output-folders/{spec_id}/mapping.json").json()
    assert published["runtime_source_manifest"][0]["runtime_filename"] == filenames[0]
    assert published["runtime_source_manifest"][0]["original_filename"] == "data.csv"
    assert published["runtime_source_manifest"][0]["file_type"] == "csv"


def test_three_candidate_previews_publish_transparently(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import adaptive_pipeline
    from byok import save_organization_api_key
    from config import get_settings
    from db_ops import get_session
    from sandbox_worker import CandidateRequest, CandidateResult, _execute

    monkeypatch.setattr(
        adaptive_pipeline,
        "get_settings",
        lambda: replace(get_settings(), candidate_worker_url="http://127.0.0.1:8001"),
    )

    with get_session() as session:
        save_organization_api_key(
            session,
            uuid.UUID(registered_client["organization_id"]),
            "test-byok-key",
            "https://api.openai.com/v1",
        )
    spec = client.post(
        f"/clients/{registered_client['id']}/mapping-specs",
        json={
            "source_raw_file_ids": ingested_batch["raw_file_ids"],
            "target_schema": client_with_schema["schema"],
        },
    )
    assert spec.status_code == 200, spec.text
    spec_id = spec.json()["id"]
    assert client.post(f"/mapping-specs/{spec_id}/propose").status_code == 200
    assert (
        client.post(
            f"/mapping-specs/{spec_id}/approve", json={"reviewer": "tester"}
        ).status_code
        == 200
    )

    calls = 0
    prompts: list[str] = []

    def propose(messages: list[dict[str, str]], **_kwargs: object) -> dict[str, object]:
        prompts.append(messages[-1]["content"])
        return {"script": _SCRIPT}

    def preview(script: str, mapping: dict, sources: dict[str, str]) -> CandidateResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            return CandidateResult(
                passed=False,
                error="sensitive source row in failure detail",
                failure_type="ColumnNotFoundError",
            )
        if calls == 2:
            failed_validation = b"record_id,full_name,score\n,Alice,88.5\n"
            return CandidateResult(
                passed=True,
                outputs={"records.csv": base64.b64encode(failed_validation).decode()},
            )
        monkeypatch.setenv("SANDBOX_WORKER", "true")
        return _execute(
            CandidateRequest(script=script, mapping=mapping, sources=sources)
        )

    monkeypatch.setattr(adaptive_pipeline, "call_mapping_llm", propose)
    monkeypatch.setattr(adaptive_pipeline, "_request_preview", preview)
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 200, response.text
    assert response.json()["attempt"] == 3
    assert response.json()["status"] == "passed"
    assert calls == 3
    assert "ColumnNotFoundError" in prompts[1]
    assert "sensitive source row in failure detail" in prompts[1]
    assert "records.record_id.not_null" in prompts[2]
    candidates = client.get(f"/mapping-specs/{spec_id}/candidates").json()
    assert [candidate["status"] for candidate in candidates] == [
        "failed",
        "failed",
        "passed",
    ]
    assert candidates[2]["mode"] == "script"
    assert candidates[2]["script"] == _SCRIPT
    assert client.post(f"/mapping-specs/{spec_id}/candidates").status_code == 422
    assert calls == 3

    from dependencies import get_artifact_store

    store = get_artifact_store()
    candidate_id = uuid.UUID(response.json()["id"])
    assert store.read_artifact(candidate_id, "pipeline.py") == _SCRIPT.encode()
    source_name = candidates[2]["result"]["source_snapshots"][0]
    saved_source = store.read_artifact(candidate_id, f"source_{source_name}")
    store.write_artifact(candidate_id, f"source_{source_name}", b"changed")
    assert (
        client.post(
            f"/mapping-specs/{spec_id}/candidates/{candidate_id}/approve"
        ).status_code
        == 422
    )
    store.write_artifact(candidate_id, f"source_{source_name}", saved_source)
    saved_preview = store.read_artifact(candidate_id, "records.csv")
    store.write_artifact(candidate_id, "records.csv", b"record_id\n999\n")
    assert (
        client.post(
            f"/mapping-specs/{spec_id}/candidates/{candidate_id}/approve"
        ).status_code
        == 422
    )
    store.write_artifact(candidate_id, "records.csv", saved_preview)

    from routers import api

    monkeypatch.setattr(
        api,
        "get_settings",
        lambda: replace(get_settings(), candidate_worker_url="http://127.0.0.1:8001"),
    )
    for path in ("generate", "output-folder"):
        assert client.post(f"/mapping-specs/{spec_id}/{path}").status_code == 409

    execution = client.post(f"/mapping-specs/{spec_id}/execute")
    assert execution.status_code == 200, execution.text
    run_id = execution.json()["execution_run_id"]
    assert client.get(f"/execution-runs/{run_id}").json()["status"] == "success"
    assert "Alice" in client.get(f"/output-folders/{spec_id}/results.csv").text
    assert (
        client.post(
            f"/mapping-specs/{spec_id}/candidates/{response.json()['id']}/approve"
        ).status_code
        == 422
    )


@pytest.mark.parametrize("failure", ["syntax", "runtime"])
def test_identical_failed_drafts_stop_early_across_requests(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    import adaptive_pipeline
    from dependencies import get_artifact_store
    from sandbox_worker import CandidateResult

    _enable_worker(monkeypatch)
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    script = "def broken(:\n" if failure == "syntax" else "pass\n"
    model_calls = 0
    worker_calls = 0

    def propose(*_args: object, **_kwargs: object) -> dict:
        nonlocal model_calls
        model_calls += 1
        return {"script": script}

    def preview(*_args: object, **_kwargs: object) -> CandidateResult:
        nonlocal worker_calls
        worker_calls += 1
        return CandidateResult(
            passed=False,
            failure_type="TypeError",
            failure_message="'Expr' object is not subscriptable",
            script_line=1,
            execution_phase="execution",
            return_code=1,
        )

    monkeypatch.setattr(adaptive_pipeline, "call_mapping_llm", propose)
    monkeypatch.setattr(adaptive_pipeline, "_request_preview", preview)
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "failed"
    assert response.json()["attempt"] == 2
    candidates = client.get(f"/mapping-specs/{spec_id}/candidates").json()
    assert candidates[-1]["result"]["stop_reason"] == "duplicate_failure"
    assert candidates[-1]["result"]["duplicate_of"] == candidates[0]["id"]
    for candidate in candidates:
        assert (
            get_artifact_store().read_artifact(
                uuid.UUID(candidate["id"]), "pipeline.py"
            )
            == script.encode()
        )
    for route in ("candidates", "execute"):
        retry = client.post(f"/mapping-specs/{spec_id}/{route}")
        assert retry.status_code == 422, retry.text
        assert "same generated script failed identically" in retry.text
    assert model_calls == 2
    assert worker_calls == (0 if failure == "syntax" else 2)


def test_candidate_budget_cannot_be_extended_after_three_failures(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import adaptive_pipeline
    from byok import save_organization_api_key
    from config import get_settings
    from db_ops import get_session
    from sandbox_worker import CandidateResult

    with get_session() as session:
        save_organization_api_key(
            session,
            uuid.UUID(registered_client["organization_id"]),
            "test-byok-key",
            "https://api.openai.com/v1",
        )
    spec = client.post(
        f"/clients/{registered_client['id']}/mapping-specs",
        json={
            "source_raw_file_ids": ingested_batch["raw_file_ids"],
            "target_schema": client_with_schema["schema"],
        },
    )
    spec_id = spec.json()["id"]
    assert client.post(f"/mapping-specs/{spec_id}/propose").status_code == 200
    assert (
        client.post(
            f"/mapping-specs/{spec_id}/approve", json={"reviewer": "tester"}
        ).status_code
        == 200
    )
    monkeypatch.setattr(
        adaptive_pipeline,
        "get_settings",
        lambda: replace(get_settings(), candidate_worker_url="http://127.0.0.1:8001"),
    )
    monkeypatch.setattr(
        adaptive_pipeline,
        "call_mapping_llm",
        lambda *_args, **_kwargs: {"script": f"{_SCRIPT}\n# revision {uuid.uuid4()}"},
    )
    executions = 0

    def fail_preview(*_args: object, **_kwargs: object) -> CandidateResult:
        nonlocal executions
        executions += 1
        return CandidateResult(passed=False, failure_type="ComputeError")

    monkeypatch.setattr(adaptive_pipeline, "_request_preview", fail_preview)
    result = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "failed"
    assert result.json()["attempt"] == 3
    assert executions == 3
    assert client.post(f"/mapping-specs/{spec_id}/candidates").status_code == 422
    assert executions == 3
    assert (
        client.post(
            f"/mapping-specs/{spec_id}/candidates/{result.json()['id']}/approve"
        ).status_code
        == 422
    )


def test_worker_unavailable_does_not_consume_the_budget(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Infrastructural failures release the reserved attempt and retry clean."""
    import adaptive_pipeline

    _enable_worker(monkeypatch)
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    monkeypatch.setattr(
        adaptive_pipeline,
        "call_mapping_llm",
        lambda *_args, **_kwargs: {"script": f"{_SCRIPT}\n# revision {uuid.uuid4()}"},
    )

    def unreachable(*_args: object, **_kwargs: object) -> None:
        import httpx

        request = httpx.Request("POST", "http://127.0.0.1:8001/execute")
        raise adaptive_pipeline.WorkerUnavailableError(
            "Candidate worker is unavailable; no attempt was consumed"
        ) from httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(adaptive_pipeline, "_request_preview", unreachable)
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 503, response.text
    assert "no attempt was consumed" in response.json()["detail"]
    assert client.get(f"/mapping-specs/{spec_id}/candidates").json() == []

    # A working preview starts from attempt 1: the outage was free.
    from sandbox_worker import CandidateResult

    monkeypatch.setattr(
        adaptive_pipeline,
        "_request_preview",
        lambda *_args, **_kwargs: CandidateResult(
            passed=False, failure_type="ComputeError"
        ),
    )
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 200, response.text
    # The fresh request uses the full budget: the outage consumed none of it.
    assert response.json()["attempt"] == 3
    attempts = [
        item["attempt"]
        for item in client.get(f"/mapping-specs/{spec_id}/candidates").json()
    ]
    assert attempts == [1, 2, 3]
    assert len(_execution_runs(spec_id)) == 0


@pytest.fixture
def agent_transport(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Emulate the harness executing code, never a separate verification call."""
    import adaptive_pipeline
    from agent_runner import AgentResult
    from config import get_settings
    from sandbox_worker import CandidateRequest, _execute

    settings = replace(
        get_settings(),
        pipeline_generator="opencode",
        candidate_worker_url="http://127.0.0.1:8001",
    )
    monkeypatch.setattr(adaptive_pipeline, "get_settings", lambda: settings)
    monkeypatch.setenv("SANDBOX_WORKER", "true")
    state = {"requests": [], "script": _SCRIPT, "preflights": 0}

    class FakeRunner:
        def preflight(self, provider: object) -> None:
            state["preflights"] += 1
            if state.get("preflight_error"):
                raise state["preflight_error"]

        def run(self, request: object) -> AgentResult:
            state["requests"].append(request)
            if state.get("run_error"):
                raise state["run_error"]
            script = state["script"]
            executed = _execute(
                CandidateRequest(
                    script=script,
                    mapping=request.mapping,
                    sources=request.sources,
                )
            )
            assert executed.passed, executed.error
            return AgentResult(
                attempt_id=request.attempt_id,
                status="completed",
                script=script,
                outputs=executed.outputs,
                metadata={"session_id": "fixture-session", "model_steps": 4},
            )

    monkeypatch.setattr(
        adaptive_pipeline, "AgentRunner", lambda *args, **kwargs: FakeRunner()
    )

    def no_verifier(*args: object, **kwargs: object) -> None:
        pytest.fail("OpenCode outputs must go to human review, not a verifier")

    monkeypatch.setattr(adaptive_pipeline, "_request_preview", no_verifier)

    def no_legacy(*args: object, **kwargs: object) -> None:
        pytest.fail("OpenCode must not invoke the legacy outer repair loop")

    monkeypatch.setattr(adaptive_pipeline, "call_mapping_llm", no_legacy)
    return state


def test_agent_one_run_retains_outputs_for_human_review(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    agent_transport: dict,
) -> None:
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    response = client.post(f"/mapping-specs/{spec_id}/execute")
    assert response.status_code == 200, response.text
    assert response.json()["review_status"] == "pending"
    assert len(agent_transport["requests"]) == 1
    request = agent_transport["requests"][0]
    assert (
        request.mapping["runtime_source_manifest"][0]["runtime_filename"]
        in request.sources
    )
    assert request.provider.api_key.get_secret_value() == "test-byok-key"
    candidates = client.get(f"/mapping-specs/{spec_id}/candidates").json()
    assert len(candidates) == 1
    assert candidates[0]["status"] == "approved"
    assert candidates[0]["result"]["generator"] == "opencode"
    assert candidates[0]["result"]["validation"] == []
    assert candidates[0]["result"]["review_required"] is True
    assert candidates[0]["result"]["agent"]["session_id"] == "fixture-session"
    review = client.get(f"/results/{response.json()['execution_run_id']}")
    assert review.status_code == 200
    assert "Alice" in client.get(f"/output-folders/{spec_id}/results.csv").text
    from dependencies import get_artifact_store

    assert (
        get_artifact_store()
        .read_artifact(uuid.UUID(candidates[0]["id"]), "pipeline.py")
        .decode()
        == agent_transport["script"]
    )
    accepted = client.post(
        f"/execution-runs/{response.json()['execution_run_id']}/approve"
    )
    assert accepted.status_code == 200
    assert accepted.json()["review_status"] == "approved"
    assert accepted.json()["reviewed_by_user_id"]
    assert len(agent_transport["requests"]) == 1


@pytest.mark.parametrize("cloud_storage", [False, True])
def test_agent_results_page_handles_missing_optional_artifacts_without_report_lookup(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    agent_transport: dict,
    monkeypatch: pytest.MonkeyPatch,
    cloud_storage: bool,
) -> None:
    from dependencies import get_artifact_store
    from google.api_core.exceptions import NotFound
    from workflow import get_result_review

    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    execution = client.post(f"/mapping-specs/{spec_id}/execute")
    assert execution.status_code == 200, execution.text
    run_id = uuid.UUID(execution.json()["execution_run_id"])
    store = get_artifact_store()
    original_read = store.read_artifact
    reads = []

    def read_artifact(spec_id: uuid.UUID, filename: str) -> bytes:
        reads.append(filename)
        if filename.endswith(".py"):
            error = NotFound if cloud_storage else FileNotFoundError
            raise error("Optional Python artifact not found")
        return original_read(spec_id, filename)

    monkeypatch.setattr(store, "read_artifact", read_artifact)
    review = get_result_review(run_id)
    assert review["pipeline_py"] is None
    assert review["results_csv"]
    page = client.get(f"/results/{run_id}")
    assert page.status_code == 200, page.text
    assert "Agent report" not in page.text
    assert "report.md" not in reads


def test_agent_failed_preflight_consumes_no_attempt(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    agent_transport: dict,
) -> None:
    from pipeline_diagnostics import PipelineExecutionError

    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    agent_transport["preflight_error"] = PipelineExecutionError(
        "Provider setup failed", 503
    )
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 503
    assert client.get(f"/mapping-specs/{spec_id}/candidates").json() == []
    assert agent_transport["requests"] == []


def test_agent_invalid_model_configuration_does_not_echo_input(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    agent_transport: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import adaptive_pipeline

    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    misplaced = "private-credential-" * 20
    settings = replace(adaptive_pipeline.get_settings(), pipeline_model=misplaced)
    monkeypatch.setattr(adaptive_pipeline, "get_settings", lambda: settings)
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 503
    assert "private-credential" not in response.text
    assert agent_transport["requests"] == []
    assert agent_transport["preflights"] == 0
    assert client.get(f"/mapping-specs/{spec_id}/candidates").json() == []


def test_agent_dispatch_disconnect_blocks_overlapping_attempt(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    agent_transport: dict,
) -> None:
    from agent_runner import AgentDispatchUncertainError

    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    agent_transport["run_error"] = AgentDispatchUncertainError(
        "Runner status unknown", 503
    )
    assert client.post(f"/mapping-specs/{spec_id}/candidates").status_code == 503
    candidates = client.get(f"/mapping-specs/{spec_id}/candidates").json()
    assert candidates[0]["status"] == "running"
    retry = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert retry.status_code == 422
    assert "already running" in retry.text
    assert len(agent_transport["requests"]) == 1


def test_agent_outputs_are_not_automatically_verified(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    agent_transport: dict,
) -> None:
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    agent_transport["script"] = _SCRIPT.replace(
        "frame.select(",
        "frame = frame.with_columns(pl.lit(None).cast(pl.Int64).alias('record_id'))\n"
        "frame.select(",
    )
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready"
    assert response.json()["attempt"] == 1
    assert len(agent_transport["requests"]) == 1
    candidates = client.get(f"/mapping-specs/{spec_id}/candidates").json()
    assert candidates[0]["result"]["validation"] == []
    assert candidates[0]["result"]["review_required"] is True
    execution = client.post(f"/mapping-specs/{spec_id}/execute")
    assert execution.status_code == 200
    assert execution.json()["review_status"] == "pending"
    rejected = client.post(
        f"/execution-runs/{execution.json()['execution_run_id']}/reject",
        json={"reason": "Human reviewer found missing required values"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["review_status"] == "rejected"
    assert len(agent_transport["requests"]) == 1


def test_agent_failures_have_no_outer_repair_loop(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    agent_transport: dict,
) -> None:
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    agent_transport["run_error"] = RuntimeError("Harness did not complete")
    first = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert first.json()["attempt"] == 1
    assert len(agent_transport["requests"]) == 1
    for attempt in (2, 3):
        retried = client.post(f"/mapping-specs/{spec_id}/candidates")
        assert retried.json()["attempt"] == attempt
        assert retried.json()["status"] == "failed"
    assert client.post(f"/mapping-specs/{spec_id}/candidates").status_code == 422
    assert len(agent_transport["requests"]) == 3
    assert len({request.attempt_id for request in agent_transport["requests"]}) == 3
    assert _execution_runs(spec_id) == []


@pytest.mark.parametrize("invalid", ["dtype", "allowed_values", "column_order"])
def test_agent_schema_correctness_is_for_human_review(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    agent_transport: dict,
    invalid: str,
) -> None:
    from copy import deepcopy

    schema = deepcopy(client_with_schema)
    schema["schema"]["tables"][0]["columns"][1]["allowed_values"] = ["Alice", "Bob"]
    spec_id = _approved_spec(client, registered_client, schema, ingested_batch)
    if invalid == "column_order":
        script = _SCRIPT.replace(
            "frame.select('record_id', 'full_name', 'score')",
            "frame.select('score', 'record_id', 'full_name')",
        )
    else:
        column = "record_id" if invalid == "dtype" else "full_name"
        script = _SCRIPT.replace(
            "frame.select(",
            f"frame = frame.with_columns(pl.lit('unexpected').alias('{column}'))\n"
            "frame.select(",
        )
    agent_transport["script"] = script
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready"
    candidates = client.get(f"/mapping-specs/{spec_id}/candidates").json()
    assert candidates[0]["result"]["review_required"] is True
    assert candidates[0]["result"]["validation"] == []
    assert len(agent_transport["requests"]) == 1
    assert _execution_runs(spec_id) == []


def test_agent_uses_existing_worker_endpoint_only(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    agent_transport: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import adaptive_pipeline

    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    factory = adaptive_pipeline.AgentRunner
    urls = []

    def runner(url: str, **kwargs: object) -> object:
        urls.append(url)
        return factory(url, **kwargs)

    monkeypatch.setattr(adaptive_pipeline, "AgentRunner", runner)
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert urls == ["http://127.0.0.1:8001"]
    assert _execution_runs(spec_id) == []


def test_stale_running_preview_is_reclaimed_and_budgeted(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prepare request that died is reclaimed as a failed attempt."""
    import adaptive_pipeline
    from db_ops import get_session
    from sandbox_worker import CandidateResult

    _enable_worker(monkeypatch)
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    stale_created = datetime.now(UTC).replace(tzinfo=None) - timedelta(
        seconds=adaptive_pipeline.CANDIDATE_LEASE_SECONDS + 60
    )
    with get_session() as session:
        session.add(
            adaptive_pipeline.PipelineCandidate(
                mapping_spec_id=uuid.UUID(spec_id),
                attempt=1,
                status="running",
                mode="pending",
                script="",
                created_at=stale_created,
            )
        )
        session.commit()

    calls = 0

    def propose(
        _messages: list[dict[str, str]], **_kwargs: object
    ) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"script": _SCRIPT}

    monkeypatch.setattr(adaptive_pipeline, "call_mapping_llm", propose)
    monkeypatch.setattr(
        adaptive_pipeline,
        "_request_preview",
        lambda *_args, **_kwargs: CandidateResult(
            passed=False, failure_type="ComputeError"
        ),
    )
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 200, response.text
    # The reclaimed attempt still consumed the budget: this request runs the
    # remaining two attempts, both of which fail in the mocked preview.
    assert response.json()["attempt"] == 3
    assert response.json()["status"] == "failed"
    assert calls == 2

    candidates = client.get(f"/mapping-specs/{spec_id}/candidates").json()
    assert candidates[0]["status"] == "failed"
    assert "lease expired" in candidates[0]["result"]["error"]
    assert client.post(f"/mapping-specs/{spec_id}/candidates").status_code == 422
    assert calls == 2


def test_fresh_running_candidate_blocks_new_preview(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lease that has not expired still serializes prepare requests."""
    import adaptive_pipeline
    from db_ops import get_session

    _enable_worker(monkeypatch)
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    with get_session() as session:
        session.add(
            adaptive_pipeline.PipelineCandidate(
                mapping_spec_id=uuid.UUID(spec_id),
                attempt=1,
                status="running",
                mode="pending",
                script="",
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        session.commit()

    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 422
    assert "already running" in response.json()["detail"]
    assert len(_execution_runs(spec_id)) == 0


def test_candidate_save_cannot_resurrect_a_reclaimed_row(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
) -> None:
    """Writes are conditional so a stale request cannot overwrite a reclaim."""
    import adaptive_pipeline
    from db_ops import get_session

    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    with get_session() as session:
        row = adaptive_pipeline.PipelineCandidate(
            mapping_spec_id=uuid.UUID(spec_id),
            attempt=1,
            status="failed",
            mode="plan",
            script="",
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        drifted = adaptive_pipeline.PipelineCandidate(
            id=row.id,
            mapping_spec_id=row.mapping_spec_id,
            attempt=1,
            status="passed",
            mode="plan",
            script="reclaimed",
        )
    with pytest.raises(adaptive_pipeline.CandidateSupersededError):
        adaptive_pipeline._save_candidate(drifted, expected_status="running")
    with get_session() as session:
        assert session.get(adaptive_pipeline.PipelineCandidate, row.id).status == (
            "failed"
        )


@pytest.mark.parametrize(
    "operation",
    [
        "record_execution_run",
        "record_validation_results",
        "record_staging_metadata",
        "finish_execution_run",
    ],
)
@pytest.mark.parametrize("failure", [SystemExit, RuntimeError])
def test_reconcile_resumes_interrupted_publication(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    failure: type[BaseException],
) -> None:
    """A crash between approval and publication resumes without new records."""
    import adaptive_pipeline
    import sandbox_worker
    from db_ops import get_session
    from models import PipelineCandidate, StagingTable, ValidationResult
    from sandbox_worker import CandidateRequest

    _enable_worker(monkeypatch)
    monkeypatch.setenv("SANDBOX_WORKER", "true")
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    monkeypatch.setattr(
        adaptive_pipeline,
        "call_mapping_llm",
        lambda *_args, **_kwargs: {"script": _SCRIPT},
    )
    monkeypatch.setattr(
        adaptive_pipeline,
        "_request_preview",
        lambda script, mapping, sources: sandbox_worker._execute(
            CandidateRequest(script=script, mapping=mapping, sources=sources)
        ),
    )
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "passed"
    candidate_id = response.json()["id"]

    # Simulate a crash between creating the run and recording its results:
    # SystemExit bypasses the exception handler, as a killed process would.
    # The patch is scoped to the approve call so reconciliation is unaffected.
    original = getattr(adaptive_pipeline, operation)

    def crash(*args: object, **kwargs: object) -> None:
        original(*args, **kwargs)
        raise failure("interrupted publication")

    with pytest.MonkeyPatch.context() as crash_patch:
        crash_patch.setattr(adaptive_pipeline, operation, crash)
        with pytest.raises(failure):
            adaptive_pipeline.approve_candidate(
                uuid.UUID(spec_id), uuid.UUID(candidate_id), "tester"
            )

    with get_session() as session:
        row = session.get(PipelineCandidate, uuid.UUID(candidate_id))
        assert row is not None
        returned_to_review = (
            operation == "record_execution_run" and failure is RuntimeError
        )
        assert row.status == ("passed" if returned_to_review else "publishing")
    runs = _execution_runs(spec_id)
    assert len(runs) == (0 if operation == "record_execution_run" else 1)
    if runs:
        with get_session() as session:
            validations = session.exec(
                select(ValidationResult).where(
                    ValidationResult.execution_run_id == runs[0].id
                )
            ).all()
            assert len(validations) == (
                len(row.result["validation"])
                if operation == "finish_execution_run"
                else 0
            )

    action = "approve" if returned_to_review else "reconcile"
    resumed = client.post(
        f"/mapping-specs/{spec_id}/candidates/{candidate_id}/{action}"
    )
    assert resumed.status_code == 200, resumed.text
    stuck_run_id = uuid.UUID(resumed.json()["execution_run_id"])
    if runs:
        assert stuck_run_id == runs[0].id

    assert client.get(f"/execution-runs/{stuck_run_id}").json()["status"] == "success"
    assert "Alice" in client.get(f"/output-folders/{spec_id}/results.csv").text
    with get_session() as session:
        row = session.get(PipelineCandidate, uuid.UUID(candidate_id))
        assert row is not None and row.status == "approved"
        # Completion records the operator who reconciled the publication.
        assert row.approved_by == "00000000-0000-0000-0000-000000000000"
        recorded = list(
            session.exec(
                select(ValidationResult).where(
                    ValidationResult.execution_run_id == stuck_run_id
                )
            ).all()
        )
        assert len(recorded) == len(row.result["validation"])
        tables = session.exec(
            select(StagingTable).where(StagingTable.execution_run_id == stuck_run_id)
        ).all()
        assert len(tables) == 1
    assert len(_execution_runs(spec_id)) == 1


def test_reconcile_rejects_tampered_artifacts(
    client: TestClient,
    registered_client: dict,
    client_with_schema: dict,
    ingested_batch: dict,
    mock_openai: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconciliation re-verifies hashes and rolls back on any mismatch."""
    import adaptive_pipeline
    import sandbox_worker
    from db_ops import get_session
    from dependencies import get_artifact_store
    from models import PipelineCandidate
    from sandbox_worker import CandidateRequest

    _enable_worker(monkeypatch)
    monkeypatch.setenv("SANDBOX_WORKER", "true")
    spec_id = _approved_spec(
        client, registered_client, client_with_schema, ingested_batch
    )
    monkeypatch.setattr(
        adaptive_pipeline,
        "call_mapping_llm",
        lambda *_args, **_kwargs: {"script": _SCRIPT},
    )
    monkeypatch.setattr(
        adaptive_pipeline,
        "_request_preview",
        lambda script, mapping, sources: sandbox_worker._execute(
            CandidateRequest(script=script, mapping=mapping, sources=sources)
        ),
    )
    response = client.post(f"/mapping-specs/{spec_id}/candidates")
    assert response.status_code == 200, response.text
    candidate_id = response.json()["id"]

    # Simulate the crash before any publication checkpoint existed.
    with get_session() as session:
        row = session.get(PipelineCandidate, uuid.UUID(candidate_id))
        assert row is not None
        row.status = "publishing"
        session.add(row)
        session.commit()

    store = get_artifact_store()
    store.write_artifact(uuid.UUID(candidate_id), "records.csv", b"record_id\n999\n")
    response = client.post(
        f"/mapping-specs/{spec_id}/candidates/{candidate_id}/reconcile"
    )
    assert response.status_code == 422

    with get_session() as session:
        row = session.get(PipelineCandidate, uuid.UUID(candidate_id))
        assert row is not None and row.status == "passed"
        assert "publishing_run_id" not in row.result
        assert adaptive_pipeline.PUBLISH_STAGE not in row.result
    assert len(_execution_runs(spec_id)) == 0
