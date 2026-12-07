"""Reimbursement runs: claims are paid on their own, no longer with salary.

`reimbursement_runs` (one open run per company and month) and its lines, one per
claim. Approving a run marks what it paid: `reimbursement_claims.
paid_in_reimbursement_run_id`, `expense_claims.reimbursed_in_reimbursement_run_id`
and, for Expense Genie claims, `linked_claim_payments.reimbursement_run_id`
(whose `run_id` becomes optional: a payment is by a payroll run, as before, or
by a reimbursement run, never both). A travel advance balance records the run in
`advance_settlements.payroll_refund_ref`, as "reimbursement_run:<id>".

Nothing already paid changes: claims paid by approved payroll runs keep
`paid_in_run_id` / `reimbursed_in_run_id`, and those runs keep their payslips.

Revision ID: e3b7a1c9d4f2
Revises: d5a9c3e7f1b2
Create Date: 2026-12-07
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "e3b7a1c9d4f2"
down_revision = "d5a9c3e7f1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    uuid = postgresql.UUID(as_uuid=True)
    jsonb = postgresql.JSONB(astext_type=sa.Text())

    def timestamps() -> list[sa.Column]:
        return [
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        ]

    def user_fk(column: str, name: str) -> sa.Column:
        return sa.Column(
            column,
            uuid,
            sa.ForeignKey("users.id", ondelete="SET NULL", name=name),
            nullable=True,
        )

    op.create_table(
        "reimbursement_runs",
        sa.Column("id", uuid, primary_key=True),
        sa.Column(
            "tenant_id", uuid, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "legal_entity_id",
            uuid,
            sa.ForeignKey(
                "legal_entities.id",
                ondelete="RESTRICT",
                name="fk_reimbursement_runs_legal_entity_id",
            ),
            nullable=False,
        ),
        sa.Column("period_year", sa.Integer(), nullable=False),
        sa.Column("period_month", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), server_default="draft", nullable=False),
        sa.Column("payment_date", sa.Date(), nullable=True),
        sa.Column("employee_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("item_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("total_amount", sa.Numeric(16, 2), server_default="0", nullable=False),
        sa.Column("source_reports", jsonb, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("notices", jsonb, server_default=sa.text("'[]'::jsonb"), nullable=False),
        user_fk("created_by_user_id", "fk_reimbursement_runs_created_by"),
        sa.Column("collected_at", sa.DateTime(timezone=True), nullable=True),
        user_fk("collected_by_user_id", "fk_reimbursement_runs_collected_by"),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        user_fk("approved_by_user_id", "fk_reimbursement_runs_approved_by"),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        user_fk("paid_by_user_id", "fk_reimbursement_runs_paid_by"),
        *timestamps(),
        sa.CheckConstraint(
            "status IN ('draft', 'pending_review', 'approved', 'paid')",
            name="ck_reimbursement_runs_status",
        ),
        sa.CheckConstraint("period_month BETWEEN 1 AND 12", name="ck_reimbursement_runs_month"),
    )
    op.create_index("ix_reimbursement_runs_tenant_id", "reimbursement_runs", ["tenant_id"])
    op.create_index(
        "ix_reimbursement_runs_legal_entity_id", "reimbursement_runs", ["legal_entity_id"]
    )
    op.create_index(
        "uq_reimbursement_run_open_period",
        "reimbursement_runs",
        ["tenant_id", "legal_entity_id", "period_year", "period_month"],
        unique=True,
        postgresql_where=sa.text("status IN ('draft', 'pending_review')"),
    )

    op.create_table(
        "reimbursement_run_lines",
        sa.Column("id", uuid, primary_key=True),
        sa.Column(
            "tenant_id", uuid, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "run_id",
            uuid,
            sa.ForeignKey(
                "reimbursement_runs.id",
                ondelete="CASCADE",
                name="fk_reimbursement_run_lines_run_id",
            ),
            nullable=False,
        ),
        sa.Column(
            "employee_id",
            uuid,
            sa.ForeignKey(
                "employees.id",
                ondelete="RESTRICT",
                name="fk_reimbursement_run_lines_employee_id",
            ),
            nullable=False,
        ),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("basis", sa.Text(), nullable=True),
        sa.Column("source_type", sa.String(40), nullable=False),
        sa.Column("source_id", sa.String(128), nullable=False),
        sa.Column("source", jsonb, server_default=sa.text("'{}'::jsonb"), nullable=False),
        *timestamps(),
        sa.UniqueConstraint(
            "run_id", "source_type", "source_id", name="uq_reimbursement_run_line_source"
        ),
    )
    op.create_index(
        "ix_reimbursement_run_lines_tenant_id", "reimbursement_run_lines", ["tenant_id"]
    )
    op.create_index("ix_reimbursement_run_lines_run_id", "reimbursement_run_lines", ["run_id"])
    op.create_index(
        "ix_reimbursement_run_lines_employee_id", "reimbursement_run_lines", ["employee_id"]
    )

    op.add_column(
        "reimbursement_claims",
        sa.Column(
            "paid_in_reimbursement_run_id",
            uuid,
            sa.ForeignKey(
                "reimbursement_runs.id",
                ondelete="RESTRICT",
                name="fk_reimbursement_claims_paid_in_reimbursement_run_id",
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "expense_claims",
        sa.Column(
            "reimbursed_in_reimbursement_run_id",
            uuid,
            sa.ForeignKey(
                "reimbursement_runs.id",
                ondelete="RESTRICT",
                name="fk_expense_claims_reimbursed_in_reimbursement_run_id",
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "linked_claim_payments",
        sa.Column(
            "reimbursement_run_id",
            uuid,
            sa.ForeignKey(
                "reimbursement_runs.id",
                ondelete="RESTRICT",
                name="fk_linked_claim_payments_reimbursement_run_id",
            ),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_linked_claim_payments_reimbursement_run_id",
        "linked_claim_payments",
        ["reimbursement_run_id"],
    )
    op.alter_column("linked_claim_payments", "run_id", existing_type=uuid, nullable=True)
    op.create_check_constraint(
        "ck_linked_claim_payments_one_run",
        "linked_claim_payments",
        "num_nonnulls(run_id, reimbursement_run_id) = 1",
    )


def downgrade() -> None:
    op.drop_constraint("ck_linked_claim_payments_one_run", "linked_claim_payments", type_="check")
    # A payment recorded by a reimbursement run has no payroll run to fall back
    # on; the downgrade refuses rather than losing the double-pay guard.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM linked_claim_payments WHERE run_id IS NULL) "
        "THEN RAISE EXCEPTION 'Expense Genie claims were paid by reimbursement runs; "
        "downgrading would forget them'; END IF; END $$"
    )
    op.alter_column(
        "linked_claim_payments",
        "run_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
    op.drop_index(
        "ix_linked_claim_payments_reimbursement_run_id", table_name="linked_claim_payments"
    )
    op.drop_column("linked_claim_payments", "reimbursement_run_id")
    op.drop_column("expense_claims", "reimbursed_in_reimbursement_run_id")
    op.drop_column("reimbursement_claims", "paid_in_reimbursement_run_id")
    op.drop_table("reimbursement_run_lines")
    op.drop_table("reimbursement_runs")
