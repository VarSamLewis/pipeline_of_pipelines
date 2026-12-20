"""Bounded candidate generation, isolated previews, and human-gated publishing."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import polars as pl
from agent_runner import (
    AgentDispatchUncertainError,
    AgentNotStartedError,
    AgentProvider,
    AgentRequest,
    AgentRunner,
)
from byok import get_organization_api_key, get_organization_provider_base_url
from codegen import (
    generated_artifact_filenames,
    pipeline_generation_messages,
    script_from_proposal,
    validate_script_proposal,
)
from config import get_settings
from db_ops import get_mapping_spec, get_raw_file_by_id, get_session
from dependencies import get_artifact_store, get_object_store
from mapping import call_mapping_llm
from mapping_specs import load_mapping_spec, load_target_schema_from_spec
from models import (
    Client,
    ExecutionStatus,
    MappingSpec,
    MappingSpecStatus,
    PipelineCandidate,
)
from pipeline import run_validation_tests
from pipeline_diagnostics import (
    PipelineExecutionError,
    candidate_execution_error,
    failure_details,
    log_failure,
    runtime_error_feedback,
    safe_error_text,
    syntax_error_feedback,
)
from repositories.executions import (
    finish_execution_run,
    record_execution_run,
    record_staging_metadata,
    record_validation_results,
)
from sandbox_worker import (
    MAX_OUTPUT_BYTES,
    MAX_SOURCE_BYTES,
    MAX_TOTAL_SOURCE_BYTES,
    CandidateRequest,
    CandidateResult,
)
from sqlmodel import select

MAX_CANDIDATE_RUNS = 3  # Generation attempts, including syntax and preview failures.
# The API caps requests at 600s; agent deployments must enforce a lifetime below
# 480s. Keep the lease beyond both so an uncertain dispatched run cannot overlap
# a replacement after a client disconnect.
CANDIDATE_LEASE_SECONDS = 900


class CandidateSupersededError(RuntimeError):
    """The candidate row changed state elsewhere; this writer must stop."""


class WorkerUnavailableError(RuntimeError):
    """The candidate worker could not be reached; attempts are not consumed."""


class PreviewExecutionError(ValueError):
    """Retain raw worker errors; only vetted structured details reach the model."""

    def __init__(
        self,
        message: str,
        failure_type: str | None,
        worker_result: CandidateResult | None = None,
    ) -> None:
        super().__init__(message)
        self.failure_type = failure_type or "ProcessError"
        self.worker_result = worker_result


def _source_snapshots(mapping: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """Read bounded immutable inputs; never forward runtime secrets to worker."""
    with get_session() as session:
        files = [
            get_raw_file_by_id(session, uuid.UUID(value))
            for value in mapping["source_raw_file_ids"]
        ]
        if any(file is None for file in files):
            raise ValueError("A source snapshot is no longer available")
        sources: dict[str, str] = {}
        hashes: dict[str, str] = {}
        total = 0
        for file in files:
            assert file is not None
            if file.client_id != uuid.UUID(mapping["client_id"]):
                raise ValueError("Source snapshot belongs to another client")
            if file.size_bytes > MAX_SOURCE_BYTES:
                raise ValueError(
                    "Source exceeds 2 MiB preview limit; no script was run"
                )
            name = f"{file.id}_{file.original_filename}"
            if "/" in name or "\\" in name or len(name) > 217:
                raise ValueError("Invalid source snapshot filename")
            data = get_object_store().get(file.storage_key)
            total += len(data)
            if len(data) > MAX_SOURCE_BYTES or total > MAX_TOTAL_SOURCE_BYTES:
                raise ValueError(
                    "Sources exceed 4 MiB preview limit; no script was run"
                )
            digest = hashlib.sha256(data).hexdigest()
            if digest != file.sha256:
                raise ValueError("Source snapshot hash mismatch")
            sources[name] = base64.b64encode(data).decode()
            hashes[str(file.id)] = digest
        return sources, hashes


def _mapping_hash(mapping: dict[str, Any]) -> str:
    # Ancestry is immutable metadata, not transformation content. Omitting it
    # also keeps retained pre-revision candidates verifiable after migration.
    content = {
        key: value
        for key, value in mapping.items()
        if key not in {"parent_mapping_spec_id", "root_mapping_spec_id"}
    }
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, default=str).encode()
    ).hexdigest()


def _request_preview(
    script: str, mapping: dict[str, Any], sources: dict[str, str]
) -> CandidateResult:
    url = get_settings().candidate_worker_url.rstrip("/")
    if not url:
        raise RuntimeError("Isolated candidate worker is not configured")
    headers: dict[str, str] = {}
    if url.startswith("https://"):
        from google.auth.transport.requests import Request
        from google.oauth2.id_token import fetch_id_token

        token = cast(Any, fetch_id_token)(Request(), url)
        headers["Authorization"] = f"Bearer {token}"
    elif not (get_settings().auth_bypass_local and url.startswith("http://127.0.0.1:")):
        raise RuntimeError("Candidate worker must use authenticated HTTPS")
    try:
        response = httpx.post(
            f"{url}/execute",
            json=CandidateRequest(
                script=script, mapping=mapping, sources=sources
            ).model_dump(),
            headers=headers,
            timeout=48,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        # Timeouts, connection errors, and worker 5xx are infrastructural.
        raise WorkerUnavailableError(
            "Candidate worker is unavailable; no attempt was consumed"
        ) from exc
    return CandidateResult.model_validate(response.json())


def _reserve_attempt(spec_id: uuid.UUID) -> PipelineCandidate:
    with get_session() as session:
        spec = session.exec(
            select(MappingSpec).where(MappingSpec.id == spec_id).with_for_update()
        ).first()
        if spec is None or spec.status != MappingSpecStatus.APPROVED:
            raise ValueError("Approve the mapping before preparing candidate code")
        previous = list(
            session.exec(
                select(PipelineCandidate)
                .where(PipelineCandidate.mapping_spec_id == spec_id)
                .order_by(cast(Any, PipelineCandidate.attempt))
            ).all()
        )
        # A prepare request that timed out or crashed never reported back and
        # would otherwise block this mapping version forever. Reclaim stale
        # running rows as failed attempts; they still count toward the budget.
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(
            seconds=CANDIDATE_LEASE_SECONDS
        )
        for item in previous:
            if item.status == "running" and item.created_at < cutoff:
                item.status = "failed"
                item.result = {"error": "Preview lease expired; no result was reported"}
                session.add(item)
        if any(item.status == "running" for item in previous):
            raise ValueError("A candidate preview is already running")
        if any(
            item.status in {"ready", "passed", "publishing", "approved"}
            for item in previous
        ):
            raise ValueError("A candidate is already awaiting review or approved")
        if previous and previous[-1].result.get("stop_reason") == "duplicate_failure":
            raise candidate_execution_error(previous[-1])
        if len(previous) >= MAX_CANDIDATE_RUNS:
            raise ValueError(
                "Three generation attempts exhausted for this mapping version"
            )
        candidate = PipelineCandidate(
            mapping_spec_id=spec_id,
            attempt=len(previous) + 1,
            status="running",
            mode="pending",
            script="",
        )
        session.add(candidate)
        session.commit()
        session.refresh(candidate)
        return candidate


def _save_candidate(candidate: PipelineCandidate, expected_status: str) -> None:
    """Update candidate fields only while the row still holds expected_status.

    The conditional update prevents a request whose row was reclaimed by the
    lease expiry from resurrecting it after a concurrent request took over.
    """
    with get_session() as session:
        row = session.exec(
            select(PipelineCandidate)
            .where(
                PipelineCandidate.id == candidate.id,
                PipelineCandidate.status == expected_status,
            )
            .with_for_update()
        ).first()
        if row is None:
            raise CandidateSupersededError(
                "Candidate was reclaimed or finalized elsewhere; no update applied"
            )
        row.status = candidate.status
        row.mode = candidate.mode
        row.plan = candidate.plan
        row.script = candidate.script
        row.source_hashes = candidate.source_hashes
        row.result = candidate.result
        row.approved_by = candidate.approved_by
        row.approved_at = candidate.approved_at
        session.add(row)
        session.commit()
        session.refresh(row)


def _discard_attempt(candidate: PipelineCandidate) -> None:
    """Delete a reserved attempt row after an infrastructural failure.

    The preview never ran, so the attempt budget stays intact for a retry.
    """
    with get_session() as session:
        row = _lock_candidate(session, candidate.id, status="running")
        if row is not None:
            session.delete(row)
            session.commit()


def _reload_candidate(candidate: PipelineCandidate) -> PipelineCandidate:
    """Replace in-memory state with the row's authoritative database state."""
    with get_session() as session:
        fresh = session.get(PipelineCandidate, candidate.id)
        if fresh is not None:
            candidate.status = fresh.status
            candidate.mode = fresh.mode
            candidate.plan = fresh.plan
            candidate.script = fresh.script
            candidate.source_hashes = fresh.source_hashes
            candidate.result = fresh.result
            candidate.approved_by = fresh.approved_by
            candidate.approved_at = fresh.approved_at
    return candidate


def prepare_candidate(spec_id: uuid.UUID) -> PipelineCandidate:
    """Prepare a candidate using the explicitly configured generation backend."""
    if get_settings().pipeline_generator == "opencode":
        return _prepare_agent_candidate(spec_id)
    if not get_settings().candidate_worker_url:
        raise PipelineExecutionError(
            "Isolated candidate worker is not configured. No script was executed. "
            "Configure CANDIDATE_WORKER_URL and redeploy before retrying; changing "
            "the model will not fix this configuration error.",
            503,
        )
    mapping = load_mapping_spec(spec_id)
    sources, hashes = _source_snapshots(mapping)
    runtime_mapping = {
        **mapping,
        "runtime_source_manifest": [
            {
                "runtime_filename": name,
                "raw_file_id": name.split("_", 1)[0],
                "original_filename": name.split("_", 1)[-1],
                "file_type": Path(name).suffix.lower().lstrip("."),
            }
            for name in sorted(sources)
        ],
    }
    with get_session() as session:
        spec = get_mapping_spec(session, spec_id)
        client = session.get(Client, spec.client_id) if spec else None
        if client is None or client.organization_id is None:
            raise ValueError("Client organization not found")
        key = get_organization_api_key(session, client.organization_id)
        provider = get_organization_provider_base_url(session, client.organization_id)
    if not key or not provider:
        raise ValueError("Configure an organization model provider before preview")
    feedback = "None"
    previous_script = ""
    seen_failures = {
        str(item.result["failure_fingerprint"]): str(item.id)
        for item in get_candidates(spec_id)
        if item.status == "failed" and item.result.get("failure_fingerprint")
    }
    while True:
        candidate = _reserve_attempt(spec_id)
        settings = get_settings()
        model = (
            settings.pipeline_model
            if candidate.attempt == 1
            else settings.pipeline_repair_model
        )
        model_stage = "generation" if candidate.attempt == 1 else "repair"
        stage = "model_generation"
        try:
            proposal = call_mapping_llm(
                pipeline_generation_messages(
                    runtime_mapping, "mapping.json", feedback, previous_script
                ),
                model=model,
                api_key=key,
                base_url=provider,
                timeout_seconds=settings.pipeline_model_timeout_seconds,
            )
            stage = "script_validation"
            script = script_from_proposal(proposal)
            previous_script = script
            candidate.script = script
            candidate.plan = runtime_mapping
            candidate.mode = "script"
            candidate.source_hashes = hashes
            stage = "script_storage"
            get_artifact_store().write_artifact(
                candidate.id, "pipeline.py", script.encode()
            )
            stage = "script_validation"
            validate_script_proposal(proposal)
            stage = "worker_execution"
            preview = _request_preview(script, runtime_mapping, sources)
            if not preview.passed:
                raise PreviewExecutionError(
                    preview.error or "Candidate failed in worker",
                    preview.failure_type,
                    preview,
                )
            stage = "output_validation"
            frames = {
                Path(name).stem: pl.read_csv(io.BytesIO(base64.b64decode(content)))
                for name, content in preview.outputs.items()
                if Path(name).name == name and name.endswith(".csv")
            }
            if not frames:
                raise ValueError("Candidate produced no valid target tables")
            target_schema = load_target_schema_from_spec(mapping)
            if set(frames) != {table.name for table in target_schema.tables}:
                raise ValueError(
                    "Candidate output tables do not match the target schema"
                )
            for table in target_schema.tables:
                if {column.name for column in table.columns} != set(
                    frames[table.name].columns
                ):
                    raise ValueError(
                        "Candidate output columns do not match the target schema"
                    )
            validation = run_validation_tests(frames, mapping["columns"], target_schema)
            failures = [test["test_name"] for test in validation if not test["passed"]]
            if failures:
                raise ValueError("Validation checks failed: " + ", ".join(failures))
            stage = "artifact_storage"
            store = get_artifact_store()
            output_hashes: dict[str, str] = {}
            for name, encoded in preview.outputs.items():
                data = base64.b64decode(encoded)
                store.write_artifact(
                    candidate.id,
                    name,
                    data,
                )
                output_hashes[name] = hashlib.sha256(data).hexdigest()
            source_names = list(sources)
            for name, encoded in sources.items():
                store.write_artifact(
                    candidate.id, f"source_{name}", base64.b64decode(encoded)
                )
            candidate.result = {
                "model": model,
                "model_stage": model_stage,
                "outputs": list(preview.outputs),
                "output_hashes": output_hashes,
                "source_snapshots": source_names,
                "validation": validation,
                "mapping_hash": _mapping_hash(mapping),
                "script_sha256": hashlib.sha256(script.encode()).hexdigest(),
            }
            candidate.status = "passed"
            stage = "candidate_recording"
            _save_candidate(candidate, expected_status="running")
            return candidate
        except CandidateSupersededError:
            # Another actor reclaimed or finalized this attempt; its state is
            # already recorded. Stop without touching the attempt budget.
            return _reload_candidate(candidate)
        except WorkerUnavailableError as exc:
            # Infrastructural failure, not a candidate failure: release the
            # reserved attempt so an outage does not consume the budget.
            log_failure(
                "pipeline_worker_unavailable",
                mapping_spec_id=spec_id,
                candidate_id=candidate.id,
                attempt=candidate.attempt,
                model=model,
                model_stage=model_stage,
                stage="worker_dispatch",
                error_type=type(exc).__name__,
                diagnostic=safe_error_text(str(exc.__cause__ or exc), key),
                http_status=503,
            )
            _discard_attempt(candidate)
            raise
        except Exception as exc:
            details = failure_details(stage, exc, key)
            details.update(model=model, model_stage=model_stage)
            duplicate = False
            if candidate.script:
                details["script_sha256"] = hashlib.sha256(
                    candidate.script.encode()
                ).hexdigest()
                identity = str(exc)
                if isinstance(exc, PreviewExecutionError) and exc.worker_result:
                    identity = json.dumps(
                        {
                            "message": exc.worker_result.failure_message or str(exc),
                            "line": exc.worker_result.script_line,
                            "phase": exc.worker_result.execution_phase,
                        },
                        sort_keys=True,
                    )
                fingerprint = hashlib.sha256(
                    json.dumps(
                        {
                            "script": details["script_sha256"],
                            "stage": stage,
                            "type": details["error_type"],
                            "error": identity,
                        },
                        sort_keys=True,
                    ).encode()
                ).hexdigest()
                details["failure_fingerprint"] = fingerprint
                duplicate = fingerprint in seen_failures
                if duplicate:
                    details["stop_reason"] = "duplicate_failure"
                    details["duplicate_of"] = seen_failures[fingerprint]
                else:
                    seen_failures[fingerprint] = str(candidate.id)
            log_failure(
                "pipeline_candidate_failed",
                mapping_spec_id=spec_id,
                candidate_id=candidate.id,
                attempt=candidate.attempt,
                **details,
            )
            try:
                candidate.status = "failed"
                candidate.result = {
                    "error": safe_error_text(str(exc), key, limit=None),
                    **details,
                }
                _save_candidate(candidate, expected_status="running")
            except CandidateSupersededError:
                return _reload_candidate(candidate)
            # Repairs are orchestrated here, never by the worker. Forward the
            # full worker error/traceback with credentials redacted.
            checks = (
                re.findall(r"[\w.-]+\.(?:not_null|unique|positive)", str(exc))
                if str(exc).startswith("Validation checks failed: ")
                else []
            )
            failure_type = getattr(exc, "failure_type", type(exc).__name__)
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", failure_type):
                failure_type = "ProcessError"
            feedback = f"{failure_type}; checks: {', '.join(checks[:10])}"
            if stage == "script_validation" and isinstance(exc, SyntaxError):
                feedback += "\n" + syntax_error_feedback(exc, previous_script, key)
            if isinstance(exc, PreviewExecutionError) and exc.worker_result:
                feedback += "\n" + runtime_error_feedback(
                    exc.worker_result, previous_script, key
                )
            if duplicate or candidate.attempt == MAX_CANDIDATE_RUNS:
                return candidate


def _prepare_agent_candidate(spec_id: uuid.UUID) -> PipelineCandidate:
    """One fresh harness run, never the legacy outer generation/repair loop."""
    settings = get_settings()
    if not settings.candidate_worker_url:
        raise PipelineExecutionError(
            "OpenCode requires CANDIDATE_WORKER_URL for the existing worker service. "
            "No legacy fallback or script execution was attempted.",
            503,
        )
    mapping = load_mapping_spec(spec_id)
    if mapping.get("status") != MappingSpecStatus.APPROVED.value:
        raise ValueError("Approve the mapping before preparing candidate code")
    sources, hashes = _source_snapshots(mapping)
    runtime_mapping = {
        **mapping,
        "runtime_source_manifest": [
            {
                "runtime_filename": name,
                "raw_file_id": name.split("_", 1)[0],
                "original_filename": name.split("_", 1)[-1],
                "file_type": Path(name).suffix.lower().lstrip("."),
            }
            for name in sorted(sources)
        ],
    }
    with get_session() as session:
        spec = get_mapping_spec(session, spec_id)
        client = session.get(Client, spec.client_id) if spec else None
        if client is None or client.organization_id is None:
            raise ValueError("Client organization not found")
        key = get_organization_api_key(session, client.organization_id)
        endpoint = get_organization_provider_base_url(session, client.organization_id)
    if not key or not endpoint:
        raise PipelineExecutionError(
            "Configure an organization model provider first", 503
        )
    try:
        provider = AgentProvider.model_validate(
            {
                "model": settings.pipeline_model,
                "base_url": endpoint,
                "api_key": key,
                "runtime": settings.agent_provider_runtime,
            }
        )
    except ValueError as exc:
        # Validation errors embed input values; a misplaced key must not be echoed.
        raise PipelineExecutionError(
            "Invalid agent provider/model configuration", 503
        ) from exc
    runner = AgentRunner(
        settings.candidate_worker_url, allow_local=settings.auth_bypass_local
    )
    preflight_metadata = runner.preflight(provider)  # Before candidate reservation.
    candidate = _reserve_attempt(spec_id)
    candidate.plan = runtime_mapping
    candidate.source_hashes = hashes
    candidate.mode = "script"
    candidate.result = {"generator": "opencode", "preflight": preflight_metadata}
    stage = "agent_execution"
    try:
        result = runner.run(
            AgentRequest(
                attempt_id=candidate.id,
                provider=provider,
                mapping=runtime_mapping,
                sources=sources,
                timeout_seconds=settings.agent_timeout_seconds,
            )
        )
        # Persist useful failures too. Never trust the agent's report as acceptance.
        candidate.result = {
            "generator": "opencode",
            "agent_status": result.status,
            "agent": result.metadata,
            "preflight": preflight_metadata,
        }
        stage = "artifact_storage"
        store = get_artifact_store()
        for name, text in result.diagnostics.items():
            if name not in {"events.jsonl", "runner.log", "report.md"}:
                raise ValueError("Unexpected agent diagnostic filename")
            if len(text.encode()) > 2 * 1024 * 1024:
                raise ValueError("Agent diagnostics exceed limit")
            store.write_artifact(
                candidate.id, name, safe_error_text(text, key, limit=None).encode()
            )
        if result.script:
            candidate.script = result.script
            stage = "script_storage"
            store.write_artifact(candidate.id, "pipeline.py", result.script.encode())
        stage = "agent_execution"
        if result.status == "timed_out":
            raise TimeoutError("OpenCode exceeded the configured run deadline")
        if result.status != "completed":
            raise ValueError(result.error or f"Agent run {result.status}")
        if "report.md" not in result.diagnostics:
            raise ValueError("Agent did not produce the required report")
        # Artifact integrity/size checks are not correctness verification. The
        # harness owns execution/testing; the existing result-review flow is human.
        script_from_proposal({"script": result.script})
        if not result.outputs:
            raise ValueError("Agent produced no output artifacts")
        stage = "artifact_storage"
        output_hashes = {}
        total = 0
        for name, encoded in result.outputs.items():
            if Path(name).name != name or not name.endswith(".csv") or "\\" in name:
                raise ValueError("Invalid agent output filename")
            data = base64.b64decode(encoded, validate=True)
            total += len(data)
            if total > MAX_OUTPUT_BYTES:
                raise ValueError("Agent outputs exceed artifact size limit")
            store.write_artifact(candidate.id, name, data)
            output_hashes[name] = hashlib.sha256(data).hexdigest()
        for name, encoded in sources.items():
            store.write_artifact(
                candidate.id, f"source_{name}", base64.b64decode(encoded)
            )
        candidate.result.update(
            outputs=list(result.outputs),
            output_hashes=output_hashes,
            source_snapshots=list(sources),
            validation=[],
            review_required=True,
            mapping_hash=_mapping_hash(mapping),
            script_sha256=hashlib.sha256(candidate.script.encode()).hexdigest(),
        )
        candidate.status = "ready"
        stage = "candidate_recording"
        _save_candidate(candidate, expected_status="running")
    except AgentNotStartedError:
        _discard_attempt(candidate)
        raise
    except AgentDispatchUncertainError:
        # A lost HTTP response is not proof the remote process stopped. Keep the
        # running lease (900s > runner/deployment deadlines) until safe reclaim.
        _save_candidate(candidate, expected_status="running")
        raise
    except CandidateSupersededError:
        return _reload_candidate(candidate)
    except Exception as exc:
        details = failure_details(stage, exc, key)
        details["worker_requested"] = True
        candidate.status = "failed"
        candidate.result.update(error=safe_error_text(str(exc), key), **details)
        log_failure(
            "pipeline_candidate_failed",
            mapping_spec_id=spec_id,
            candidate_id=candidate.id,
            attempt=candidate.attempt,
            **details,
        )
        try:
            _save_candidate(candidate, expected_status="running")
        except CandidateSupersededError:
            return _reload_candidate(candidate)
    return candidate


def get_candidates(spec_id: uuid.UUID) -> list[PipelineCandidate]:
    with get_session() as session:
        return list(
            session.exec(
                select(PipelineCandidate)
                .where(PipelineCandidate.mapping_spec_id == spec_id)
                .order_by(cast(Any, PipelineCandidate.attempt))
            ).all()
        )


PUBLISH_STAGE = "publish_stage"


def _lock_candidate(
    session: Any, candidate_id: uuid.UUID, status: str
) -> PipelineCandidate | None:
    """Lock the candidate row for update only while it holds `status`."""
    return cast(
        "PipelineCandidate | None",
        session.exec(
            select(PipelineCandidate)
            .where(
                PipelineCandidate.id == candidate_id,
                PipelineCandidate.status == status,
            )
            .with_for_update()
        ).first(),
    )


def _publish_candidate(candidate_id: uuid.UUID, reviewer: str) -> uuid.UUID:
    """Publish a candidate whose row is in the `publishing` state.

    Every stage checkpoints its progress on the candidate row, so an
    interrupted publication can be reconciled without duplicating execution
    runs or validation records. Verification happens before any side effect;
    artifact writes are idempotent overwrites; the append-only record stage is
    guarded by its checkpoint.
    """
    store = get_artifact_store()
    run_id: uuid.UUID | None = None
    try:
        # Stage 1: verify every retained hash before touching anything shared.
        with get_session() as session:
            row = _lock_candidate(session, candidate_id, status="publishing")
            if row is None:
                raise CandidateSupersededError("Candidate is not awaiting publication")
            spec_id = row.mapping_spec_id
            if row.result.get("mapping_hash") != _mapping_hash(
                load_mapping_spec(spec_id)
            ):
                raise ValueError(
                    "Mapping changed since preview; create a new mapping version"
                )
            if (
                row.result.get("script_sha256")
                != hashlib.sha256(row.script.encode()).hexdigest()
            ):
                raise ValueError("Candidate code changed since preview")
            for name in row.result["source_snapshots"]:
                raw_file_id = name.split("_", 1)[0]
                data = store.read_artifact(candidate_id, f"source_{name}")
                if hashlib.sha256(data).hexdigest() != row.source_hashes[raw_file_id]:
                    raise ValueError("Candidate source snapshot changed since review")
            verified_outputs: dict[str, bytes] = {}
            for name in row.result["outputs"]:
                data = store.read_artifact(candidate_id, name)
                if (
                    hashlib.sha256(data).hexdigest()
                    != row.result["output_hashes"][name]
                ):
                    raise ValueError("Candidate preview changed since review")
                verified_outputs[name] = data
            plan = row.plan
            script = row.script
            is_agent = row.result.get("generator") == "opencode"
            output_names = list(row.result["outputs"])
            spec = get_mapping_spec(session, spec_id)
            client = session.get(Client, spec.client_id) if spec else None
            if spec is None or client is None or client.organization_id is None:
                raise ValueError("Mapping organization not found")
            client_id = client.id
            organization_id = client.organization_id

        # Stage 2: the execution run, checkpointed so a retry reuses it
        # instead of creating a duplicate.
        with get_session() as session:
            row = _lock_candidate(session, candidate_id, status="publishing")
            if row is None:
                raise CandidateSupersededError("Candidate is not awaiting publication")
            run_id_value = row.result.get("publishing_run_id")
            if run_id_value:
                run_id = uuid.UUID(run_id_value)
            else:
                run_id = record_execution_run(
                    session, client_id, spec_id, organization_id, "local"
                )
                row.result = {
                    **row.result,
                    "publishing_run_id": str(run_id),
                    PUBLISH_STAGE: "run_created",
                }
                session.add(row)
                session.commit()

        # Stage 3: write the published artifacts (idempotent overwrites).
        schema = load_target_schema_from_spec(plan)
        filenames = generated_artifact_filenames(
            schema,
            plan.get("client_name", "client"),
            plan.get("created_at"),
        )
        store.write_artifact(spec_id, filenames["pipeline"], script.encode())
        store.write_artifact(spec_id, filenames["mapping"], json.dumps(plan).encode())
        if is_agent:
            store.write_artifact(
                spec_id, "report.md", store.read_artifact(candidate_id, "report.md")
            )
        frames: dict[str, pl.DataFrame] = {}
        for name, data in verified_outputs.items():
            store.write_artifact(spec_id, name, data)
            frames[Path(name).stem] = pl.read_csv(io.BytesIO(data))
        if len(output_names) == 1:
            store.write_artifact(
                spec_id, filenames["results"], verified_outputs[output_names[0]]
            )

        # Stage 4: append-only execution records, written exactly once under
        # the row lock so a concurrent reconciler cannot double-record.
        with get_session() as session:
            row = _lock_candidate(session, candidate_id, status="publishing")
            if row is None:
                raise CandidateSupersededError(
                    "Candidate publication was finalized elsewhere"
                )
            if row.result.get(PUBLISH_STAGE) != "records_written":
                record_validation_results(session, run_id, row.result["validation"])
                record_staging_metadata(
                    session, run_id, frames, plan["columns"], schema
                )
                store.write_log(
                    run_id,
                    json.dumps(
                        {"candidate_id": str(candidate_id), "attempt": row.attempt}
                    ).encode(),
                )
                row.result = {**row.result, PUBLISH_STAGE: "records_written"}
                session.add(row)
                session.commit()

        # Stage 5: finalize the run and the candidate (both idempotent).
        with get_session() as session:
            row = _lock_candidate(session, candidate_id, status="publishing")
            if row is None:
                # Another actor finalized the candidate; the run already
                # finished successfully, so nothing is left to do.
                return run_id
            finish_execution_run(session, run_id, ExecutionStatus.SUCCESS)
            row.result = {**row.result, PUBLISH_STAGE: "finished"}
            row.status = "approved"
            row.approved_by = reviewer
            row.approved_at = datetime.now(UTC).replace(tzinfo=None)
            session.add(row)
            session.commit()
        return run_id
    except Exception:
        # Before any checkpoint, verification errors can return to review.
        # Once a run exists, preserve it and its checkpoints for reconciliation.
        # A storage outage must never discard committed publication progress.
        _rollback_publication(candidate_id)
        raise


def _rollback_publication(candidate_id: uuid.UUID) -> bool:
    """Return to review only if no durable publication checkpoint exists."""
    with get_session() as session:
        row = _lock_candidate(session, candidate_id, status="publishing")
        if row is None or row.result.get("publishing_run_id"):
            return False
        row.status = "ready" if row.result.get("generator") == "opencode" else "passed"
        row.result = {
            key: value
            for key, value in row.result.items()
            if key not in {"publishing_run_id", PUBLISH_STAGE}
        }
        session.add(row)
        session.commit()
        return True


def approve_candidate(
    spec_id: uuid.UUID, candidate_id: uuid.UUID, reviewer: str
) -> uuid.UUID:
    """Publish only the exact reviewed code and source snapshot results."""
    with get_session() as session:
        row = session.exec(
            select(PipelineCandidate)
            .where(
                PipelineCandidate.id == candidate_id,
                PipelineCandidate.mapping_spec_id == spec_id,
            )
            .with_for_update()
        ).first()
        if row is None or row.status not in {"ready", "passed"}:
            raise ValueError("Candidate must be ready for review")
        row.status = "publishing"
        session.add(row)
        session.commit()
    return _publish_candidate(candidate_id, reviewer)


def execute_candidate(spec_id: uuid.UUID, reviewer: str) -> uuid.UUID:
    """Retain generated artifacts for the existing human result-review flow.

    Candidate code, snapshots, hashes, and validation remain retained as audit
    records.  The person who approved the mapping does not need to operate a
    separate code-review screen to receive their target-schema output.
    """
    candidates = get_candidates(spec_id)
    pending = next(
        (item for item in candidates if item.status in {"ready", "passed"}), None
    )
    if pending is None:
        if (
            candidates
            and candidates[-1].status == "failed"
            and (
                len(candidates) >= MAX_CANDIDATE_RUNS
                or candidates[-1].result.get("stop_reason") == "duplicate_failure"
            )
        ):
            raise candidate_execution_error(candidates[-1])
        pending = prepare_candidate(spec_id)
    if pending.status not in {"ready", "passed"}:
        raise candidate_execution_error(pending)
    return approve_candidate(spec_id, pending.id, reviewer)


def reconcile_candidate(
    spec_id: uuid.UUID, candidate_id: uuid.UUID, reviewer: str
) -> uuid.UUID:
    """Finish or roll back a publication interrupted by a crash or timeout.

    All retained hashes are re-verified before any shared artifact is touched.
    """
    with get_session() as session:
        row = session.exec(
            select(PipelineCandidate)
            .where(
                PipelineCandidate.id == candidate_id,
                PipelineCandidate.mapping_spec_id == spec_id,
            )
            .with_for_update()
        ).first()
        if row is None or row.status != "publishing":
            raise ValueError("Candidate is not awaiting publication")
    return _publish_candidate(candidate_id, reviewer)
