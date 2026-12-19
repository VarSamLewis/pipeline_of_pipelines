"""Separate human review decisions from technical execution outcomes."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_result_review"
down_revision = "0007_two_role_permissions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    existing = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns(
            "executionrun", schema="pipeline"
        )
    }
    for column in (
        sa.Column(
            "review_status", sa.String(), nullable=False, server_default="PENDING"
        ),
        sa.Column("reviewed_by_user_id", sa.Uuid()),
        sa.Column("reviewed_at", sa.DateTime()),
        sa.Column("review_reason", sa.Text()),
    ):
        if column.name not in existing:
            op.add_column("executionrun", column, schema="pipeline")
            if column.name == "reviewed_by_user_id":
                op.create_foreign_key(
                    "fk_executionrun_reviewer",
                    "executionrun",
                    "user",
                    ["reviewed_by_user_id"],
                    ["id"],
                    source_schema="pipeline",
                    referent_schema="pipeline",
                )
    # Old SUCCESS/FAILED values conflate execution and review. Preserve them and
    # their logs; do not invent approvals, reviewers, or completion timestamps.


def downgrade() -> None:
    raise RuntimeError("Human review records must not be discarded")
