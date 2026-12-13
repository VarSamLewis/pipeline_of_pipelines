"""Actionable pipeline failures and credential-safe structured diagnostics."""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sandbox_worker import CandidateResult

LOGGER = logging.getLogger("pipeline.execution")
if not LOGGER.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    LOGGER.addHandler(handler)
LOGGER.setLevel(logging.INFO)
LOGGER.propagate = False

_STAGES = {
    "model_generation": (502, "requesting Python code from the model provider"),
    "script_validation": (422, "checking the generated Python script"),
    "script_storage": (503, "saving the generated script to artifact storage"),
    "worker_execution": (422, "executing the script in the isolated worker"),
    "output_validation": (422, "reading and validating the worker's CSV outputs"),
    "artifact_storage": (503, "retaining validated outputs and source snapshots"),
    "candidate_recording": (500, "recording the candidate result"),
}


class PipelineExecutionError(ValueError):
    """A safe user-facing execution failure with an appropriate HTTP status."""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


def safe_error_text(message: str, secret: str | None = None) -> str:
    """Redact known credentials without logging provider request/response objects."""
    if secret:
        message = message.replace(secret, "[REDACTED]")
    message = re.sub(r"(?i)Bearer\s+[^\s\"']+", "Bearer [REDACTED]", message)
    message = re.sub(r"\b(?:sk-|AIza)[A-Za-z0-9_-]+", "[REDACTED]", message)
    message = re.sub(
        r"(?i)([?&](?:key|api_key|token|access_token)=)[^&\s\"']+",
        r"\1[REDACTED]",
        message,
    )
    return message[:2000]


def _code_excerpt(script: str, line_number: int, secret: str | None) -> str:
    lines = script.splitlines()
    start = max(0, line_number - 3)
    stop = min(len(lines), line_number + 2)
    return "\n".join(
        f"{index + 1}: {safe_error_text(lines[index], secret)[:240]}"
        for index in range(start, stop)
    )


def syntax_error_feedback(
    error: SyntaxError,
    script: str,
    secret: str | None = None,
) -> str:
    """Give the model a bounded excerpt of its own code to repair, not runtime data."""
    location = f"line {error.lineno}, column {error.offset}"
    excerpt = _code_excerpt(script, error.lineno or 1, secret)
    return (
        f"SyntaxError: {safe_error_text(error.msg, secret)} at {location}.\n"
        f"Previous generated code near the error:\n{excerpt}\n"
        "Correct this syntax error and return the complete Python script."
    )


def safe_worker_error(result: CandidateResult) -> dict[str, Any]:
    """Forward locations and known-safe messages, not arbitrary runtime/source text."""
    failure_type = result.failure_type or "ProcessError"
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", failure_type):
        failure_type = "ProcessError"
    message = "Runtime error details are retained for authorized review."
    if failure_type == "TypeError" and re.fullmatch(
        r"'(?:Expr|DataFrame|Series|LazyFrame|str|int|float|list|dict|"
        r"NoneType|bool|tuple)' "
        r"object is not (?:subscriptable|callable|iterable)",
        result.failure_message or "",
    ):
        message = result.failure_message or message
    elif failure_type == "ColumnNotFoundError":
        message = (
            "A referenced column was not found; "
            "check the catalog and column references."
        )
    elif failure_type == "FileNotFoundError":
        message = (
            "A referenced path was not found. For source reads, join --source-folder "
            "with runtime_source_manifest.runtime_filename from mapping.json. "
            "Do not use bare filenames or assume Excel inputs are CSV files."
        )
    elif failure_type in {"SchemaError", "InvalidOperationError"}:
        message = "An operation does not match the data schema; check types and casts."
    elif failure_type == "TimeoutError":
        message = "The generated script exceeded its execution time limit."
    elif failure_type == "MissingOutputError":
        message = "The generated script produced no CSV output."
    elif failure_type == "OutputLimitError":
        message = "The generated script exceeded the output size limit."
    return {
        "type": failure_type,
        "phase": result.execution_phase,
        "line": result.script_line,
        "frames": [line for line in result.script_frames if line > 0],
        "return_code": result.return_code,
        "message": message,
    }


def runtime_error_feedback(
    result: CandidateResult,
    script: str,
    secret: str | None = None,
) -> str:
    """Main-app repair guidance derived from safe worker fields and its own draft."""
    details = safe_worker_error(result)
    feedback = "Worker runtime diagnostic: " + json.dumps(details)
    lines = list(
        dict.fromkeys(
            [
                *result.script_frames[-3:],
                *([result.script_line] if result.script_line else []),
            ]
        )
    )
    for line in lines:
        if line > 0:
            feedback += (
                f"\nPrevious generated code near script line {line}:\n"
                + _code_excerpt(
                    script,
                    line,
                    secret,
                )
            )
    return feedback


def failure_details(
    stage: str, exc: Exception, secret: str | None = None
) -> dict[str, Any]:
    """Keep exact safe pre-execution errors; never log worker stderr or CSV rows."""
    status, description = _STAGES.get(stage, (500, "processing the pipeline request"))
    failure_type = str(getattr(exc, "failure_type", type(exc).__name__))
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", failure_type):
        failure_type = "ProcessError"
    if stage == "model_generation" and "timeout" in type(exc).__name__.lower():
        status = 504
    if stage == "worker_execution":
        error = (
            f"Worker execution failed ({failure_type}); "
            "stderr retained in candidate diagnostics."
        )
    elif stage == "output_validation" and not isinstance(exc, ValueError):
        error = (
            f"Could not read or validate output ({failure_type}); "
            "details retained in candidate diagnostics."
        )
    elif stage == "candidate_recording":
        # Database exceptions may embed full SQL parameters, scripts and mappings.
        error = f"Could not record candidate result ({failure_type})."
    else:
        error = safe_error_text(str(exc), secret)
    details: dict[str, Any] = {
        "stage": stage,
        "stage_description": description,
        "error_type": failure_type,
        "diagnostic": error,
        "http_status": status,
        "worker_requested": stage
        in {
            "worker_execution",
            "output_validation",
            "artifact_storage",
            "candidate_recording",
        },
    }
    if stage == "script_validation" and isinstance(exc, SyntaxError):
        details["syntax_error"] = {
            "line": exc.lineno,
            "column": exc.offset,
            "end_line": exc.end_lineno,
            "end_column": exc.end_offset,
            "reason": safe_error_text(exc.msg, secret),
        }
    worker_result = getattr(exc, "worker_result", None)
    if stage == "worker_execution" and worker_result is not None:
        details["worker_error"] = safe_worker_error(worker_result)
        details["diagnostic"] += (
            f" Phase: {worker_result.execution_phase or 'unknown'}, "
            f"script line: {worker_result.script_line or 'unknown'}. "
            f"{details['worker_error']['message']}"
        )
    return details


def log_failure(event: str, **fields: Any) -> None:
    """Emit one JSON line that Cloud Logging can index by mapping and attempt."""
    LOGGER.error(
        json.dumps({"severity": "ERROR", "message": event, **fields}, default=str)
    )


def candidate_execution_error(candidate: Any) -> PipelineExecutionError:
    """Explain the stage and reference instead of blaming output or model size."""
    result = candidate.result
    stage = result.get("stage")
    description = result.get("stage_description", "an unrecorded stage (older attempt)")
    if result.get("stop_reason") == "duplicate_failure":
        message = (
            f"Pipeline repair stopped after {candidate.attempt} generation attempts: "
            "the same generated script failed identically again. "
            "No further automatic retries will be made. "
        )
    else:
        message = (
            f"Pipeline preparation stopped after {candidate.attempt} "
            "generation attempts. "
        )
    message += f"Last failure occurred while {description}. "
    if stage in {"model_generation", "script_validation", "script_storage"}:
        message += "This attempt failed before any script reached the worker. "
    if stage in {"script_storage", "artifact_storage"}:
        message += (
            "Check artifact storage access; changing the model will not fix this. "
        )
    elif stage == "model_generation":
        message += (
            "Check provider credentials, availability, limits and response errors "
            "before changing models. "
        )
    elif stage == "script_validation":
        message += "The model response did not contain an acceptable Python script. "
    elif stage == "worker_execution":
        message += "The worker could not complete the generated script. "
    elif stage == "output_validation":
        message += (
            "The returned files could not be read or did not pass output checks. "
        )
    diagnostic = str(result.get("diagnostic", "See retained candidate diagnostics"))[
        :500
    ]
    message += (
        f"Diagnostic: {diagnostic}. "
        f"Reference: mapping {candidate.mapping_spec_id}, candidate {candidate.id}. "
        "Review the attempt diagnostics before creating a new mapping version to retry."
    )
    return PipelineExecutionError(message, int(result.get("http_status", 422)))
