"""Off days decided on a shift's calendar.

`shifts.calendar_days` holds single dates HR marked off, or working, over the
shift's repeating pattern: `{"2026-12-08": "off", "2026-12-12": "working"}`.
Empty for every existing shift, so nothing changes until HR marks a date.

Revision ID: d3a7f1c5e9b2
Revises: c5e9a3f7b1d4
Create Date: 2026-11-30
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "d3a7f1c5e9b2"
down_revision = "c5e9a3f7b1d4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "shifts",
        sa.Column(
            "calendar_days",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("shifts", "calendar_days")
