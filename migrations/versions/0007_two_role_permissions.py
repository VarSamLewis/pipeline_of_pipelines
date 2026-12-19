"""Normalize memberships without elevating any user to platform admin."""

from __future__ import annotations

from alembic import op

revision = "0007_two_role_permissions"
down_revision = "0006_mapping_revisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE pipeline.organizationmembership SET role = 'MEMBER'")
    op.execute("UPDATE pipeline.betainvitation SET role = 'MEMBER'")


def downgrade() -> None:
    raise RuntimeError("Previous organization admin roles cannot be inferred")
