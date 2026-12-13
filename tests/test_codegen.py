"""Pipeline generation delegates transformations to the model, not a compiler."""

from __future__ import annotations

import base64
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import codegen
import pytest
from models import TargetSchema
from sandbox_worker import MAX_SCRIPT_BYTES, CandidateRequest, _execute


@pytest.mark.parametrize("script", [None, "", "  ", 42])
def test_script_proposal_requires_code(script: object) -> None:
    with pytest.raises(ValueError, match="no Python code"):
        codegen.validate_script_proposal({"script": script})


def test_script_proposal_is_checked_without_execution(tmp_path: Path) -> None:
    destination = tmp_path / "must-not-exist"
    script = f"open({str(destination)!r}, 'w').write('not executed')\n"
    assert codegen.validate_script_proposal({"script": script}) == script
    assert not destination.exists()
    with pytest.raises(SyntaxError):
        codegen.validate_script_proposal({"script": "def broken("})
    with pytest.raises(ValueError, match="too large"):
        codegen.validate_script_proposal({"script": "#" * (MAX_SCRIPT_BYTES + 1)})
    with pytest.raises(ValueError, match="Only complete Python script"):
        codegen.validate_script_proposal({"mode": "plan", "overrides": []})


def test_generation_uses_model_code_and_worker_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = TargetSchema.model_validate(
        {
            "name": "periods",
            "tables": [
                {
                    "name": "periods",
                    "columns": [
                        {"name": "reporting_period", "dtype": "String"},
                    ],
                }
            ],
        }
    )
    mapping = {
        "client_id": str(uuid.uuid4()),
        "target_schema_json": schema.model_dump(),
        "columns": [{"polars_expression": "col('period').str.extract('(x)')[1]"}],
    }
    # The model fixes the invalid mapping expression in its complete script.
    script = """\
import argparse
from pathlib import Path
import polars as pl
parser = argparse.ArgumentParser()
parser.add_argument('--source-folder', type=Path)
parser.add_argument('--output-folder', type=Path)
args = parser.parse_args()
frame = pl.read_csv(next(args.source_folder.glob('*.csv')))
pattern = r'(\\d{4})\\s*([1-4])'
frame.select((pl.col('period').str.extract(pattern, 1) + '-Q' +
              pl.col('period').str.extract(pattern, 2)).alias('reporting_period')
).write_csv(args.output_folder / 'periods.csv')
"""
    organization_id = uuid.uuid4()

    @contextmanager
    def session():
        yield SimpleNamespace(
            get=lambda *_: SimpleNamespace(
                organization_id=organization_id,
            )
        )

    calls = []

    def propose(messages, **kwargs):
        calls.append((messages, kwargs))
        return {"script": script}

    monkeypatch.setattr(codegen, "get_session", session)
    monkeypatch.setattr(codegen, "get_organization_api_key", lambda *_: "org-key")
    monkeypatch.setattr(
        codegen,
        "get_organization_provider_base_url",
        lambda *_: "https://provider.test",
    )
    monkeypatch.setattr(codegen, "call_mapping_llm", propose)
    settings = replace(
        codegen.get_settings(),
        pipeline_model="generation-model",
        pipeline_repair_model="repair-model",
        pipeline_model_timeout_seconds=40,
    )
    monkeypatch.setattr(codegen, "get_settings", lambda: settings)
    assert codegen.generate_polars_script(mapping, schema, "mapping.json") == script
    messages, options = calls[0]
    assert options["api_key"] == "org-key"
    assert options["model"] == "generation-model"
    assert options["timeout_seconds"] == 40
    assert "org-key" not in str(messages)
    assert "--source-folder" in messages[0]["content"]
    assert "suggestions, not trusted code" in messages[0]["content"]
    assert "[1]" in messages[1]["content"]

    monkeypatch.setenv("SANDBOX_WORKER", "true")
    result = _execute(
        CandidateRequest(
            script=script,
            mapping=mapping,
            sources={
                f"{uuid.uuid4()}_input.csv": base64.b64encode(
                    b"period\n2026 3\n2025 1\n"
                ).decode()
            },
        )
    )
    assert result.passed, result.error
    assert base64.b64decode(result.outputs["periods.csv"]) == (
        b"reporting_period\n2026-Q3\n2025-Q1\n"
    )


def test_revision_prompt_includes_previous_code_not_a_plan() -> None:
    messages = codegen.pipeline_generation_messages(
        {"columns": []},
        "mapping.json",
        "TypeError",
        "print('previous')",
    )
    assert "print('previous')" in messages[1]["content"]
    assert "TypeError" in messages[1]["content"]
    assert '"overrides"' not in str(messages)


def test_execution_requires_worker_before_reading_code(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    settings = replace(codegen.get_settings(), candidate_worker_url="")
    monkeypatch.setattr(codegen, "get_settings", lambda: settings)
    with pytest.raises(RuntimeError, match="Isolated candidate worker"):
        codegen.execute_generated_pipeline(
            tmp_path / "missing.py",
            tmp_path,
            None,
            uuid.uuid4(),
        )


@pytest.mark.parametrize(
    "failure",
    ["execution", "validation", "syntax", "syntax_repeat", "execution_repeat"],
)
def test_candidate_revises_script_and_retains_attempts(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    import adaptive_pipeline as adaptive
    from models import PipelineCandidate
    from sandbox_worker import CandidateResult

    mapping = {
        "target_schema_json": {
            "name": "test",
            "tables": [
                {
                    "name": "records",
                    "columns": [
                        {"name": "id", "dtype": "Int64", "required": True},
                        {"name": "name", "dtype": "String"},
                    ],
                }
            ],
        },
        "columns": [{"target_table": "records", "target_column": "id"}],
    }
    spec_id = uuid.uuid4()
    candidates = [
        PipelineCandidate(
            mapping_spec_id=spec_id,
            attempt=attempt,
            status="running",
            mode="pending",
            script="",
        )
        for attempt in (1, 2)
    ]
    attempts = iter(candidates)
    settings = replace(
        adaptive.get_settings(),
        candidate_worker_url="http://worker",
        pipeline_model="generation-model",
        pipeline_repair_model="repair-model",
    )
    monkeypatch.setattr(adaptive, "get_settings", lambda: settings)
    monkeypatch.setattr(adaptive, "load_mapping_spec", lambda _: mapping)
    source_id = uuid.uuid4()
    source_name = f"{source_id}_input.csv"
    monkeypatch.setattr(
        adaptive, "_source_snapshots", lambda _: ({source_name: ""}, {})
    )

    @contextmanager
    def session():
        yield SimpleNamespace(
            get=lambda *_: SimpleNamespace(organization_id=uuid.uuid4())
        )

    monkeypatch.setattr(adaptive, "get_session", session)
    monkeypatch.setattr(
        adaptive,
        "get_mapping_spec",
        lambda *_: SimpleNamespace(
            client_id=uuid.uuid4(),
        ),
    )
    monkeypatch.setattr(adaptive, "get_organization_api_key", lambda *_: "org-key")
    monkeypatch.setattr(
        adaptive, "get_organization_provider_base_url", lambda *_: "url"
    )
    monkeypatch.setattr(adaptive, "_reserve_attempt", lambda _: next(attempts))
    monkeypatch.setattr(adaptive, "get_candidates", lambda _: [])
    monkeypatch.setattr(adaptive, "_save_candidate", lambda *_, **__: None)
    artifacts = {}
    monkeypatch.setattr(
        adaptive,
        "get_artifact_store",
        lambda: SimpleNamespace(
            write_artifact=lambda candidate_id, name, data: artifacts.update(
                {
                    (candidate_id, name): data,
                }
            ),
        ),
    )
    prompts = []
    models = []

    def propose(messages, **options):
        prompts.append(messages)
        models.append(options["model"])
        if failure == "syntax_repeat":
            return {"script": "# revision 1\ndef broken(:\n    pass\n"}
        if failure == "execution_repeat":
            return {"script": "# revision 1\npass\n"}
        if failure == "syntax" and len(prompts) == 1:
            return {"script": "# revision 1\ndef broken(:\n    pass\n"}
        return {"script": f"# revision {len(prompts)}\npass\n"}

    monkeypatch.setattr(adaptive, "call_mapping_llm", propose)
    passed = CandidateResult(
        passed=True,
        outputs={
            "records.csv": base64.b64encode(b"id,name\n1,Alice\n").decode(),
        },
    )
    failed = (
        CandidateResult(
            passed=False,
            failure_type="TypeError",
            error="private row",
            failure_message="'Expr' object is not subscriptable",
            script_line=2,
            execution_phase="execution",
            return_code=1,
        )
        if failure in {"execution", "execution_repeat"}
        else CandidateResult(
            passed=True,
            outputs={
                "records.csv": base64.b64encode(b"id,name\n,Alice\n").decode(),
            },
        )
    )
    previews = iter(
        [failed, failed]
        if failure == "execution_repeat"
        else [passed]
        if failure == "syntax"
        else [failed, passed]
    )
    worker_requests = []

    def preview(script, *_):
        worker_requests.append(script)
        return next(previews)

    monkeypatch.setattr(adaptive, "_request_preview", preview)

    result = adaptive.prepare_candidate(spec_id)
    repeated = failure.endswith("_repeat")
    assert result.status == ("failed" if repeated else "passed")
    assert result.mode == "script"
    assert models == ["generation-model", "repair-model"]
    assert result.result["model"] == "repair-model"
    assert result.result["model_stage"] == "repair"
    assert candidates[0].result["model"] == "generation-model"
    assert candidates[0].result["model_stage"] == "generation"
    assert {key: result.plan[key] for key in mapping} == mapping
    assert result.plan["runtime_source_manifest"] == [
        {
            "runtime_filename": source_name,
            "raw_file_id": str(source_id),
            "original_filename": "input.csv",
            "file_type": "csv",
        }
    ]
    assert source_name in prompts[0][1]["content"]
    assert candidates[0].status == "failed"
    expected_stages = {
        "execution": "worker_execution",
        "validation": "output_validation",
        "syntax": "script_validation",
        "syntax_repeat": "script_validation",
        "execution_repeat": "worker_execution",
    }
    assert candidates[0].result["stage"] == expected_stages[failure]
    assert "# revision 1" in prompts[1][1]["content"]
    assert ("private row" in str(prompts)) == (
        failure in {"execution", "execution_repeat"}
    )
    expected_feedback = {
        "execution": "TypeError",
        "validation": "records.id.not_null",
        "syntax": "line 2, column 12",
        "syntax_repeat": "line 2, column 12",
        "execution_repeat": "TypeError",
    }
    feedback = expected_feedback[failure]
    assert feedback in prompts[1][1]["content"]
    if failure in {"execution", "execution_repeat"}:
        assert "'Expr' object is not subscriptable" in prompts[1][1]["content"]
        assert '"line": 2' in prompts[1][1]["content"]
        assert '"phase": "execution"' in prompts[1][1]["content"]
    if failure in {"syntax", "syntax_repeat"}:
        assert "2: def broken(:" in prompts[1][1]["content"]
        assert candidates[0].result["syntax_error"]["line"] == 2
        assert candidates[0].script == "# revision 1\ndef broken(:\n    pass\n"
    if repeated:
        assert len(prompts) == 2
        assert result.result["stop_reason"] == "duplicate_failure"
        assert result.result["duplicate_of"] == str(candidates[0].id)
    if failure == "syntax_repeat":
        assert worker_requests == []
    elif failure == "syntax":
        assert len(worker_requests) == 1
    for candidate in candidates:
        assert artifacts[candidate.id, "pipeline.py"] == candidate.script.encode()
