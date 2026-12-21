"""One-shot OpenCode service. Deploy separately, never with application secrets.

Unlike sandbox_worker this service needs provider egress and receives one model
credential. Concurrency must be one; the container exits after each request.
"""

from __future__ import annotations

import base64
import json
import os
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from agent_runner import (
    MAX_DIAGNOSTIC_BYTES,
    AgentProvider,
    AgentRequest,
    AgentResult,
)
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pipeline_diagnostics import log_failure, safe_error_text
from sandbox_worker import (
    MAX_OUTPUT_BYTES,
    MAX_SCRIPT_BYTES,
    MAX_SOURCE_BYTES,
    MAX_TOTAL_SOURCE_BYTES,
    _exit_worker,
)

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_busy = threading.Lock()
_SOURCE_NAME = re.compile(r"^[0-9a-fA-F-]{36}_[^/\\\x00]{1,180}$")
_OUTPUT_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,179}\.csv$")
TASK = """Implement the approved mapping in mapping.json as a complete standalone
Python/Polars script pipeline.py accepting --source-folder and --output-folder.
The runtime_source_manifest gives exact UUID-prefixed filenames in sources/.
Inspect the actual files, workbook layouts, supporting evidence and target schema.
Expressions are suggestions; implement the approved transformation intent.
Use normal shell and filesystem tools to write, run, inspect and repair your code.
Run the script on sources/ and write outputs/<target_table>.csv with the target
schema columns in order. Preserve missing values in the results, including values
in required columns. Do not add schema or data-quality checks that reject results
or prevent CSV generation. Do not fabricate values or drop records to hide missing
data. Do not edit inputs, mapping or schema, or invent row exclusion rules.
Repair execution errors, but do not claim execution succeeded if it failed.
When the script runs without error, leave pipeline.py and the resulting CSVs for
the application to collect and stop. Do not write reports or extra documentation.
The application exposes your Python file and results for a person to inspect and
accept or reject. Only that person evaluates result correctness and data quality.
Make the final script reusable, listing any dependencies in a script comment.
"""


def _claim() -> None:
    if os.environ.get("AGENT_WORKER") != "true":
        raise HTTPException(503, "Dedicated agent worker is not configured")
    if not _busy.acquire(blocking=False):
        raise HTTPException(409, "Worker already used; start a fresh container")


def _read_file(path: Path, limit: int) -> bytes:
    """Reject symlinks, nonregular files, and growth beyond the collection limit."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("Invalid or oversized agent artifact")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Agent artifact exceeds collection limit")
        return data


def _run_opencode(
    root: Path, provider: AgentProvider, prompt: str, timeout: int
) -> tuple[Literal["completed", "failed", "timed_out"], dict[str, str], dict[str, Any]]:
    configuration = provider.configuration()
    (root / "opencode.json").write_text(json.dumps(configuration))
    environment = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(root / "home"),
        "TMPDIR": str(root),
        "LANG": "C.UTF-8",
        "OPENAI_API_KEY": provider.api_key.get_secret_value(),
        "OPENAI_BASE_URL": provider.base_url,
    }
    (root / "home").mkdir()
    version = subprocess.run(
        ["opencode", "--version"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout.strip()
    events = root / "events.jsonl"
    stderr = root / "runner.log"
    started = time.monotonic()
    status: Literal["completed", "failed", "timed_out"] = "completed"
    with events.open("wb") as output, stderr.open("wb") as errors:
        process = subprocess.Popen(
            [
                "opencode",
                "run",
                "--standalone",
                "--auto",
                "--model",
                configuration["model"],
                "--format",
                "json",
                prompt,
            ],
            cwd=root,
            env=environment,
            stdout=output,
            stderr=errors,
            start_new_session=True,
        )
        try:
            while process.poll() is None:
                if time.monotonic() - started >= timeout:
                    status = "timed_out"
                    break
                if any(
                    path.stat().st_size > MAX_DIAGNOSTIC_BYTES
                    for path in (events, stderr)
                ):
                    status = "failed"
                    break
                time.sleep(0.1)
        finally:
            # Stop descendants even after the CLI exits; collect only after shutdown.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    secret = provider.api_key.get_secret_value()
    diagnostics = {
        path.name: safe_error_text(
            _read_file(path, MAX_DIAGNOSTIC_BYTES).decode(errors="replace"),
            secret,
            limit=None,
        )
        for path in (events, stderr)
    }
    metadata: dict[str, Any] = {
        "image_digest": os.environ.get("AGENT_IMAGE_DIGEST"),
        "opencode_version": version,
        "model": configuration["model"],
        "upstream_model": provider.upstream_model(),
        "return_code": process.returncode,
        "duration_seconds": round(time.monotonic() - started, 3),
        "model_steps": 0,
        "usage_source": "opencode_cli_reported",
    }
    terminal = False
    for line in diagnostics["events.jsonl"].splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            status = "failed"
            continue
        if not isinstance(event, dict):
            status = "failed"
            continue
        if event.get("sessionID"):
            metadata["session_id"] = event["sessionID"]
        if event.get("type") == "error":
            status = "failed"
        if event.get("type") in {"step_start", "tool_use"}:
            terminal = False
        if event.get("type") == "text":
            # The pinned 2.1.4 CLI can emit only a completed text part, with no
            # step_finish event. Reproduced using the actual CLI and mock SSE.
            part = event.get("part", {})
            if isinstance(part, dict):
                timing = part.get("time", {})
                terminal = bool(
                    isinstance(part.get("text"), str)
                    and part["text"].strip()
                    and isinstance(timing, dict)
                    and timing.get("end") is not None
                )
        if event.get("type") == "step_finish":
            metadata["model_steps"] += 1
            part = event.get("part", {})
            if not isinstance(part, dict):
                status = "failed"
                continue
            terminal = part.get("reason") == "stop"
            # Preserve provider records, including absent/unknown cost, as-is.
            metadata.setdefault("usage_records", []).append(
                {key: part[key] for key in ("tokens", "cost") if key in part}
            )
    if status == "completed" and (process.returncode != 0 or not terminal):
        status = "failed"
    return status, diagnostics, metadata


def _execute(request: AgentRequest) -> AgentResult:
    with tempfile.TemporaryDirectory(prefix="agent-") as directory:
        root = Path(directory)
        sources = root / "sources"
        sources.mkdir()
        (root / "outputs").mkdir()
        total = 0
        if not request.sources:
            raise ValueError("Agent requires selected source snapshots")
        for name, encoded in request.sources.items():
            if (
                not _SOURCE_NAME.fullmatch(name)
                or len(encoded) > MAX_SOURCE_BYTES * 4 // 3 + 8
            ):
                raise ValueError("Invalid source snapshot")
            data = base64.b64decode(encoded, validate=True)
            total += len(data)
            if len(data) > MAX_SOURCE_BYTES or total > MAX_TOTAL_SOURCE_BYTES:
                raise ValueError("Agent source snapshots exceed limit")
            (sources / name).write_bytes(data)
        schema = request.mapping["target_schema_json"]
        (root / "mapping.json").write_text(json.dumps(request.mapping))
        (root / "target_schema.json").write_text(json.dumps(schema))
        status, diagnostics, metadata = _run_opencode(
            root, request.provider, TASK, request.timeout_seconds
        )
        result = AgentResult(
            attempt_id=request.attempt_id,
            status=status,
            diagnostics=diagnostics,
            metadata=metadata,
        )
        try:
            result.script = _read_file(root / "pipeline.py", MAX_SCRIPT_BYTES).decode()
            # Reject an agent-controlled symlink for the directory itself too.
            if (root / "outputs").is_symlink():
                raise ValueError("Output directory must not be a symlink")
            files = sorted((root / "outputs").glob("*.csv"))
            if not files:
                raise ValueError("Agent produced no CSV artifacts")
            total = 0
            for path in files:
                if not _OUTPUT_NAME.fullmatch(path.name):
                    raise ValueError("Unsafe output artifact filename")
                data = _read_file(path, MAX_OUTPUT_BYTES)
                total += len(data)
                if total > MAX_OUTPUT_BYTES:
                    raise ValueError("Agent outputs exceed limit")
                result.outputs[path.name] = base64.b64encode(data).decode()
        except (OSError, ValueError) as exc:
            result.status = "failed" if status == "completed" else result.status
            result.error = safe_error_text(
                str(exc), request.provider.api_key.get_secret_value()
            )
        # Redact all retained text, including agent-authored script and metadata.
        return AgentResult.model_validate_json(
            safe_error_text(
                result.model_dump_json(),
                request.provider.api_key.get_secret_value(),
                limit=None,
            )
        )


@app.post("/preflight")
def preflight(provider: AgentProvider) -> JSONResponse:
    _claim()
    ready = False
    metadata: dict[str, Any] = {}
    error: str | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="agent-preflight-") as directory:
            status, diagnostics, metadata = _run_opencode(
                Path(directory), provider, "Reply exactly OK. Do not use tools.", 45
            )
            ready = status == "completed"
            if not ready:
                error = f"OpenCode preflight {status}"
                error += f" (CLI exit code: {metadata.get('return_code', 'unknown')})"
                for line in diagnostics.get("events.jsonl", "").splitlines():
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict) and event.get("type") == "error":
                        error = f"{error}: {json.dumps(event.get('error', {}))}"
                stderr = diagnostics.get("runner.log", "").strip()
                if stderr:
                    error += f"; CLI diagnostic: {stderr}"
    except Exception as exc:
        # No request/provider object or environment dump reaches the response.
        error = f"OpenCode preflight setup failed ({type(exc).__name__})"
        if isinstance(exc, subprocess.CalledProcessError):
            stderr = exc.stderr
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            if isinstance(stderr, str) and stderr.strip():
                error += f": {stderr.strip()}"
        elif isinstance(exc, subprocess.TimeoutExpired):
            error += f": CLI startup exceeded {exc.timeout} seconds"
    finally:
        # Preflight is not a candidate run. Leave the instance available for /run.
        _busy.release()
    if error:
        error = safe_error_text(error, provider.api_key.get_secret_value(), limit=2000)
        log_failure("agent_preflight_failed", diagnostic=error)
    return JSONResponse(
        {"ready": ready, "metadata": metadata, "error": error},
    )


@app.post("/run")
def run(request: AgentRequest, background_tasks: BackgroundTasks) -> AgentResult:
    _claim()
    background_tasks.add_task(_exit_worker)
    try:
        return _execute(request)
    except Exception:
        return AgentResult(
            attempt_id=request.attempt_id,
            status="failed",
            error="Agent worker failed; no candidate accepted",
        )
