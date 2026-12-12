"""Actionable pipeline failures and credential-safe structured diagnostics."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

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
    return {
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
    message = (
        f"Pipeline preparation stopped after {candidate.attempt} attempts. "
        f"Last failure occurred while {description}. "
    )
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
