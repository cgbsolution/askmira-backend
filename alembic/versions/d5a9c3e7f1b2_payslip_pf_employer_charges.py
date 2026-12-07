"""The PF admin and EDLI charges inside a payslip's employer PF.

Employer PF is 13% of PF wages: the 12% contribution plus 0.5% admin and 0.5%
EDLI charges, as CTC sheets and salary registers show it (3,250 at the 25,000
ceiling). `payslips.pf_employer` holds the 13%; this column holds the charges
inside it, so the PF return (ECR) files the contribution alone. Zero for every
payslip already saved: their employer PF stays exactly as it was.

Revision ID: d5a9c3e7f1b2
Revises: b4f8d2a6c1e9
Create Date: 2026-12-07
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "d5a9c3e7f1b2"
down_revision = "b4f8d2a6c1e9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "payslips",
        sa.Column(
            "pf_employer_charges",
            sa.Numeric(12, 2),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("payslips", "pf_employer_charges")
