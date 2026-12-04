"""People who do not punch in and out, from a date.

`punch_exemptions` lists the people (directors, some admins) whose attendance
is not tracked by punches: a working day with no punch is present for them, so
they are never marked absent, never asked to regularise and never sent the
absent report. Holidays, week offs, leave and HR corrections apply as for
anyone. Dated like a shift assignment so each day keeps the rule it had.
Empty to begin with: nobody's attendance changes until HR adds someone.

Revision ID: b4f8d2a6c1e9
Revises: c2e7a9f4b1d6
Create Date: 2026-12-04
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "b4f8d2a6c1e9"
down_revision = "c2e7a9f4b1d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    uuid = postgresql.UUID(as_uuid=True)
    op.create_table(
        "punch_exemptions",
        sa.Column("id", uuid, primary_key=True),
        sa.Column(
            "tenant_id", uuid, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "employee_id",
            uuid,
            sa.ForeignKey(
                "employees.id", ondelete="CASCADE", name="fk_punch_exemptions_employee_id"
            ),
            nullable=False,
        ),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("reason", sa.String(160), nullable=True),
        sa.Column(
            "created_by_user_id",
            uuid,
            sa.ForeignKey("users.id", ondelete="SET NULL", name="fk_punch_exemptions_created_by"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_punch_exemptions_tenant_id", "punch_exemptions", ["tenant_id"])
    op.create_index("ix_punch_exemptions_employee_id", "punch_exemptions", ["employee_id"])


def downgrade() -> None:
    op.drop_table("punch_exemptions")
