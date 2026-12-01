"""Insurance cards on the employee record (the ESIC & insurance tab).

One row per card: its type, insurer, numbers, who it covers, dates and the
card's file. The ESIC number itself stays on `employees.esi_number`. Adds one
table and touches nothing that exists.

Revision ID: a7d4e1c9b6f3
Revises: f1c9a5e3b7d2
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "a7d4e1c9b6f3"
down_revision = "f1c9a5e3b7d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    uuid = postgresql.UUID(as_uuid=True)
    op.create_table(
        "employee_insurance_cards",
        sa.Column("id", uuid, primary_key=True),
        sa.Column(
            "tenant_id", uuid, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "employee_id",
            uuid,
            sa.ForeignKey(
                "employees.id", ondelete="CASCADE", name="fk_employee_insurance_cards_employee_id"
            ),
            nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("insurer", sa.String(160), nullable=True),
        sa.Column("policy_number", sa.String(64), nullable=True),
        sa.Column("card_number", sa.String(64), nullable=True),
        sa.Column("member_name", sa.String(255), nullable=True),
        sa.Column("sum_insured", sa.Numeric(14, 2), nullable=True),
        sa.Column("valid_from", sa.Date(), nullable=True),
        sa.Column("valid_until", sa.Date(), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("file_key", sa.String(160), nullable=True),
        sa.Column("file_mime_type", sa.String(128), nullable=True),
        sa.Column("file_size_bytes", sa.Integer(), nullable=True),
        sa.Column(
            "added_by_user_id",
            uuid,
            sa.ForeignKey(
                "users.id",
                ondelete="SET NULL",
                name="fk_employee_insurance_cards_added_by_user_id",
            ),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "valid_until IS NULL OR valid_from IS NULL OR valid_until >= valid_from",
            name="ck_employee_insurance_card_dates",
        ),
    )
    op.create_index(
        "ix_employee_insurance_cards_tenant_id", "employee_insurance_cards", ["tenant_id"]
    )
    op.create_index(
        "ix_employee_insurance_cards_employee_id", "employee_insurance_cards", ["employee_id"]
    )


def downgrade() -> None:
    op.drop_table("employee_insurance_cards")
