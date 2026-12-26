"""Add target-independent workflow review decisions.

Revision ID: 20261104_0003
Revises: 20261029_0002
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261104_0003"
down_revision: str | Sequence[str] | None = "20261029_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "workflow_review_decisions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("workflow_id", sa.String(length=36), nullable=False),
        sa.Column("migration_id", sa.String(length=32), nullable=False),
        sa.Column("decision", sa.String(length=16), nullable=False),
        sa.Column("artifact_checksum", sa.String(length=80), nullable=False),
        sa.Column("report_checksum", sa.String(length=80), nullable=False),
        sa.Column("evidence_fingerprint", sa.String(length=80), nullable=False),
        sa.Column("reviewer_identity", sa.String(length=512), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "decision IN ('approved', 'rejected')",
            name="ck_review_decision_value",
        ),
        sa.CheckConstraint(
            "(decision = 'rejected' AND reason IS NOT NULL AND length(trim(reason)) > 0) "
            "OR (decision = 'approved' AND reason IS NULL)",
            name="ck_review_decision_reason",
        ),
        sa.ForeignKeyConstraint(
            ["workflow_id"],
            ["migration_workflows.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workflow_id", name="uq_review_decision_workflow"),
    )
    op.create_index(
        "ix_review_decisions_reviewer_created",
        "workflow_review_decisions",
        ["reviewer_identity", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_review_decisions_reviewer_created",
        table_name="workflow_review_decisions",
    )
    op.drop_table("workflow_review_decisions")
