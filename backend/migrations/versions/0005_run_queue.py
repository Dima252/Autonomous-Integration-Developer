"""run queue columns, and which run an LLM call belongs to

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-27 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("worker", sa.Text(), nullable=True))
    op.add_column("runs", sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("runs", sa.Column("attempts", sa.Integer(), server_default="0", nullable=False))
    op.create_index(op.f("ix_runs_status_created_at"), "runs", ["status", "created_at"])
    op.add_column("usage_ledger", sa.Column("run_id", sa.Uuid(), nullable=True))
    op.create_index(op.f("ix_usage_ledger_run_id"), "usage_ledger", ["run_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_usage_ledger_run_id"), table_name="usage_ledger")
    op.drop_column("usage_ledger", "run_id")
    op.drop_index(op.f("ix_runs_status_created_at"), table_name="runs")
    op.drop_column("runs", "attempts")
    op.drop_column("runs", "lease_until")
    op.drop_column("runs", "worker")
