"""Retain explicit ancestry for immutable mapping revisions."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_mapping_revisions"
down_revision = "0005_pipeline_candidates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns(
            "mappingspec", schema="pipeline"
        )
    }
    for name in ("parent_mapping_spec_id", "root_mapping_spec_id"):
        if name not in columns:
            op.add_column("mappingspec", sa.Column(name, sa.Uuid()), schema="pipeline")
            op.create_foreign_key(
                f"fk_mappingspec_{name}",
                "mappingspec",
                "mappingspec",
                [name],
                ["id"],
                source_schema="pipeline",
                referent_schema="pipeline",
            )
            op.create_index(
                f"ix_mappingspec_{name}", "mappingspec", [name], schema="pipeline"
            )


def downgrade() -> None:
    raise RuntimeError("Mapping revision ancestry must not be discarded")
