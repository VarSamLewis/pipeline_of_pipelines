"""Execution-run persistence operations."""

from __future__ import annotations

import datetime
import uuid
from typing import Any

import polars as pl
from models import (
    ExecutionRun,
    ExecutionStatus,
    ResultReviewStatus,
    StagingColumn,
    StagingTable,
    TargetSchema,
    ValidationResult,
)
from sqlmodel import Session, select


def record_execution_run(
    session: Session,
    client_id: uuid.UUID,
    spec_id: uuid.UUID,
    organization_id: uuid.UUID,
    target_environment: str,
) -> uuid.UUID:
    """Create a run without committing the caller's transaction."""
    run = ExecutionRun(
        client_id=client_id,
        organization_id=organization_id,
        mapping_spec_id=spec_id,
        target_environment=target_environment,
        status=ExecutionStatus.RUNNING,
        started_at=datetime.datetime.now(datetime.UTC),
    )
    session.add(run)
    session.flush()
    return run.id


def finish_execution_run(
    session: Session,
    run_id: uuid.UUID,
    status: ExecutionStatus,
    error_message: str | None = None,
) -> None:
    """Finalize a run in the caller's transaction."""
    run = session.get(ExecutionRun, run_id)
    if run is None:
        raise ValueError("Execution run not found")
    run.status = status
    run.error_message = error_message
    run.finished_at = datetime.datetime.now(datetime.UTC)
    session.add(run)
    session.flush()


def record_validation_results(
    session: Session,
    execution_run_id: uuid.UUID,
    test_results: list[dict[str, Any]],
) -> list[uuid.UUID]:
    """Add validation records without committing."""
    ids = []
    for result in test_results:
        record = ValidationResult(
            execution_run_id=execution_run_id,
            test_name=result["test_name"],
            severity=result["severity"],
            passed=result["passed"],
            details=result["details"],
            recorded_at=datetime.datetime.now(datetime.UTC),
        )
        session.add(record)
        ids.append(record.id)
    session.flush()
    return ids


def record_staging_metadata(
    session: Session,
    execution_run_id: uuid.UUID,
    target_dfs: dict[str, pl.DataFrame],
    mapping_columns: list[dict[str, Any]],
    target_schema: TargetSchema,
) -> list[uuid.UUID]:
    """Add staging tables and columns in the caller's transaction."""
    ids = []
    by_target = {
        (mapping["target_table"], mapping["target_column"]): mapping
        for mapping in mapping_columns
    }
    for table_name, frame in target_dfs.items():
        table = StagingTable(
            execution_run_id=execution_run_id,
            table_name=table_name,
            row_count=len(frame),
        )
        session.add(table)
        session.flush()
        ids.append(table.id)
        for column in frame.columns:
            mapping = by_target.get((table_name, column))
            session.add(
                StagingColumn(
                    staging_table_id=table.id,
                    mapping_column_id=uuid.UUID(mapping["id"]) if mapping else None,
                    column_name=column,
                    polars_dtype=str(frame[column].dtype),
                    null_count=int(frame[column].null_count()),
                    unique_count=int(frame[column].n_unique()),
                )
            )
    session.flush()
    return ids


def review_result(
    session: Session,
    run_id: uuid.UUID,
    status: ResultReviewStatus,
    reviewer_user_id: uuid.UUID,
    reason: str = "",
) -> ExecutionRun:
    """Record one decision without rewriting execution truth or completion time."""
    run = session.exec(
        select(ExecutionRun).where(ExecutionRun.id == run_id).with_for_update()
    ).first()
    if run is None:
        raise ValueError("Execution run not found")
    if run.status != ExecutionStatus.SUCCESS:
        raise ValueError("Only successful executions can be reviewed")
    if run.review_status != ResultReviewStatus.PENDING:
        if run.review_status == status:
            return run
        raise ValueError("Result review is final; create a new mapping revision")
    run.review_status = status
    run.reviewed_by_user_id = reviewer_user_id
    run.reviewed_at = datetime.datetime.now(datetime.UTC)
    run.review_reason = reason.strip() or None
    session.add(run)
    session.flush()
    session.refresh(run)
    return run
