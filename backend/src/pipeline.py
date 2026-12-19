"""Output validation, execution recording, and staging metadata.

Generated Python/Polars execution is owned by :mod:`codegen`; this module
evaluates its outputs and persists validation and lineage metadata.
"""

from __future__ import annotations

import uuid
from typing import Any

import polars as pl
from db_ops import get_session
from models import ExecutionStatus, TargetSchema
from repositories import executions

# ---------------------------------------------------------------------------
# Validation and quality
# ---------------------------------------------------------------------------


def build_validation_tests(
    mapping_columns: list[dict[str, Any]],
    target_schema: TargetSchema,
) -> list[dict[str, Any]]:
    """Translate mapping-column tests and target schema into Polars checks."""
    target_col_map = {
        (table.name, column.name): column
        for table in target_schema.tables
        for column in table.columns
    }
    tests = []
    for col in mapping_columns:
        target_table = col["target_table"]
        tc = target_col_map.get((target_table, col["target_column"]))
        if tc and tc.required:
            tests.append(
                {
                    "name": f"{col['target_table']}.{col['target_column']}.not_null",
                    "severity": "error",
                    "target_table": target_table,
                    "column": col["target_column"],
                    "kind": "not_null",
                    "expression": (
                        f"pl.col('{col['target_column']}').is_not_null().all()"
                    ),
                }
            )
        if tc and tc.unique:
            tests.append(
                {
                    "name": f"{col['target_table']}.{col['target_column']}.unique",
                    "severity": "error",
                    "target_table": target_table,
                    "column": col["target_column"],
                    "kind": "unique",
                    "expression": f"pl.col('{col['target_column']}').is_unique().all()",
                }
            )
        for test in col.get("tests", []):
            if test == "not_null":
                expression = f"pl.col('{col['target_column']}').is_not_null().all()"
            elif test == "unique":
                expression = f"pl.col('{col['target_column']}').is_unique().all()"
            elif test == "positive":
                expression = f"(pl.col('{col['target_column']}') > 0).all()"
            else:
                expression = test
            tests.append(
                {
                    "name": f"{col['target_table']}.{col['target_column']}.{test}",
                    "severity": "warning",
                    "target_table": target_table,
                    "column": col["target_column"],
                    "kind": test,
                    "expression": expression,
                }
            )
    return tests


def run_validation_tests(
    target_dfs: dict[str, pl.DataFrame],
    mapping_columns: list[dict[str, Any]],
    target_schema: TargetSchema,
) -> list[dict[str, Any]]:
    """Run validation tests against curated DataFrames."""
    tests = build_validation_tests(mapping_columns, target_schema)
    results = []
    for test in tests:
        passed = True
        details: dict[str, Any] = {"expression": test["expression"]}
        df = target_dfs.get(test["target_table"])
        if df is None or test["column"] not in df.columns:
            results.append(
                {
                    "test_name": test["name"],
                    "severity": test["severity"],
                    "passed": False,
                    "details": {
                        **details,
                        "error": "Target table or column is missing from output",
                    },
                }
            )
            continue
        try:
            series = df[test["column"]]
            if test["kind"] == "not_null":
                passed = series.null_count() == 0
            elif test["kind"] == "unique":
                passed = series.n_unique() == len(series)
            elif test["kind"] == "positive":
                passed = bool((series > 0).all())
            else:
                raise ValueError(
                    "Unsupported validation check; only not_null, unique and "
                    "positive are supported. Custom Python is never run by the API."
                )
        except Exception as exc:
            passed = False
            details["error"] = str(exc)
        results.append(
            {
                "test_name": test["name"],
                "severity": test["severity"],
                "passed": passed,
                "details": details,
            }
        )
    return results


def compute_quality_profile(df: pl.DataFrame) -> dict[str, Any]:
    """Compute a basic quality profile for a Polars DataFrame."""
    return {
        "row_count": len(df),
        "columns": {
            name: {
                "null_count": int(df[name].null_count()),
                "unique_count": int(df[name].n_unique()),
                "dtype": str(df[name].dtype),
            }
            for name in df.columns
        },
    }


# ---------------------------------------------------------------------------
# Audit and lineage
# ---------------------------------------------------------------------------


def record_execution_run(
    client_id: uuid.UUID,
    spec_id: uuid.UUID,
    organization_id: uuid.UUID,
    target_environment: str,
) -> uuid.UUID:
    """Create an ExecutionRun record and return its UUID."""
    with get_session() as session:
        run_id = executions.record_execution_run(
            session, client_id, spec_id, organization_id, target_environment
        )
        session.commit()
        return run_id


def finish_execution_run(
    run_id: uuid.UUID,
    status: ExecutionStatus,
    error_message: str | None = None,
) -> None:
    """Finalize a persisted execution run after success or failure."""
    with get_session() as session:
        executions.finish_execution_run(session, run_id, status, error_message)
        session.commit()


def record_validation_results(
    execution_run_id: uuid.UUID,
    test_results: list[dict[str, Any]],
) -> list[uuid.UUID]:
    """Persist validation results linked to an execution run."""
    with get_session() as session:
        ids = executions.record_validation_results(
            session, execution_run_id, test_results
        )
        session.commit()
    return ids


def record_staging_metadata(
    execution_run_id: uuid.UUID,
    target_dfs: dict[str, pl.DataFrame],
    mapping_columns: list[dict[str, Any]],
    target_schema: TargetSchema,
) -> list[uuid.UUID]:
    """Persist staging table and column metadata with lineage links."""
    with get_session() as session:
        ids = executions.record_staging_metadata(
            session, execution_run_id, target_dfs, mapping_columns, target_schema
        )
        session.commit()
    return ids
