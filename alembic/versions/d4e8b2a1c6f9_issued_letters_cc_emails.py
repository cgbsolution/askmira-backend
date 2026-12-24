"""Issued letters: CC email addresses copied when a letter is issued

Revision ID: d4e8b2a1c6f9
Revises: c3f9a1d7e2b4
Create Date: 2026-12-24

Adds `cc_emails` (JSONB list of addresses, defaulting to `[]`) on
`issued_letters` so HR can copy colleagues by email when issuing a letter.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "d4e8b2a1c6f9"
down_revision: str | None = "c3f9a1d7e2b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "issued_letters",
        sa.Column(
            "cc_emails",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("issued_letters", "cc_emails")
