"""Output checks are trusted application logic, never evaluated Python strings."""

from __future__ import annotations

from pathlib import Path

import polars as pl
from models import TargetSchema
from pipeline import run_validation_tests


def test_custom_python_validation_is_not_executed(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    schema = TargetSchema.model_validate(
        {
            "name": "test",
            "tables": [
                {
                    "name": "records",
                    "columns": [
                        {"name": "id", "dtype": "Int64"},
                    ],
                }
            ],
        }
    )
    tests = run_validation_tests(
        {"records": pl.DataFrame({"id": [1]})},
        [
            {
                "target_table": "records",
                "target_column": "id",
                "tests": [
                    f"__import__('pathlib').Path({str(marker)!r}).write_text('executed')",
                ],
            }
        ],
        schema,
    )
    assert not marker.exists()
    assert tests[0]["passed"] is False
    assert "Custom Python is never run" in tests[0]["details"]["error"]


def test_fixed_checks_handle_column_names_as_data() -> None:
    name = "id'); __import__('os').system('false'); #"
    schema = TargetSchema.model_validate(
        {
            "name": "test",
            "tables": [
                {
                    "name": "records",
                    "columns": [
                        {
                            "name": name,
                            "dtype": "Int64",
                            "required": True,
                            "unique": True,
                        },
                    ],
                }
            ],
        }
    )
    tests = run_validation_tests(
        {"records": pl.DataFrame({name: [1, 2]})},
        [{"target_table": "records", "target_column": name, "tests": ["positive"]}],
        schema,
    )
    assert len(tests) == 3
    assert all(test["passed"] for test in tests)
