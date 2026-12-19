"""Canonical validated mapping edits for browser forms and JSON patches."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from database import get_session
from mapping import validate_mapping_columns
from mapping_specs import load_mapping_spec
from models import MappingColumn, ProposedMapping, SourceColumnRef, TargetSchema
from pydantic import BaseModel, ConfigDict, Field
from repositories.mappings import require_editable


class MappingColumnUpdate(BaseModel):
    """Only supported fields may be changed; omission preserves existing values."""

    model_config = ConfigDict(extra="forbid")
    source_columns: list[SourceColumnRef] = Field(default_factory=list)
    transformation_logic: str = ""
    polars_expression: str | None = None
    transformation_type: Literal["expression", "lookup", "aggregation", "filter"] = (
        "expression"
    )
    lookup_source_table: str | None = None
    lookup_key: str | None = None
    lookup_value: str | None = None
    tests: list[Literal["not_null", "unique", "positive"]] = Field(default_factory=list)


def update_mapping_column(
    spec_id: uuid.UUID, column_id: uuid.UUID, update: MappingColumnUpdate
) -> dict[str, Any]:
    """Validate the resulting mapping against its source catalog before saving."""
    with get_session() as session:
        spec = require_editable(session, spec_id)
        column = session.get(MappingColumn, column_id)
        if column is None or column.mapping_spec_id != spec.id:
            raise ValueError("Mapping column not found")
        review = load_mapping_spec(spec_id)
        values = column.model_dump()
        values["source_columns"] = column.source_columns_json
        patch = update.model_dump(mode="json", exclude_unset=True)
        values.update(patch)
        proposed = ProposedMapping.model_validate(values)
        validation = validate_mapping_columns(
            [proposed],
            TargetSchema.model_validate(spec.target_schema_json),
            review["source_catalogs"],
        )
        errors = [
            error for result in validation for error in result["validation_errors"]
        ]
        if errors:
            raise ValueError("Invalid mapping edit: " + "; ".join(errors))
        for name, value in patch.items():
            setattr(
                column,
                "source_columns_json" if name == "source_columns" else name,
                value,
            )
        session.add(column)
        session.commit()
        session.refresh(column)
        return {
            "id": str(column.id),
            "target_table": column.target_table,
            "target_column": column.target_column,
            "transformation_logic": column.transformation_logic,
            "polars_expression": column.polars_expression,
            "tests": column.tests,
        }
