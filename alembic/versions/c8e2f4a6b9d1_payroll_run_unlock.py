"""Payroll runs: an admin can unlock an approved run

Revision ID: c8e2f4a6b9d1
Revises: e3b7a1c9d4f2
Create Date: 2026-12-08

Approval is the lock. Until payslips, money, the books or a return have gone
out on the run's figures, an admin can take it back to "computed, not locked"
with a reason, recompute it and lock it again. The run keeps the last unlock
(when, who, why) and how many there have been; the audit log keeps each one.
Nothing existing changes: every run starts with no unlock.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "c8e2f4a6b9d1"
down_revision: str | None = "e3b7a1c9d4f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "payroll_runs", sa.Column("unlocked_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "payroll_runs",
        sa.Column("unlocked_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_payroll_runs_unlocked_by_user_id",
        "payroll_runs",
        "users",
        ["unlocked_by_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column("payroll_runs", sa.Column("unlock_reason", sa.Text(), nullable=True))
    op.add_column(
        "payroll_runs",
        sa.Column("unlock_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("payroll_runs", "unlock_count")
    op.drop_column("payroll_runs", "unlock_reason")
    op.drop_constraint("fk_payroll_runs_unlocked_by_user_id", "payroll_runs", type_="foreignkey")
    op.drop_column("payroll_runs", "unlocked_by_user_id")
    op.drop_column("payroll_runs", "unlocked_at")
