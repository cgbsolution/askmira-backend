"""Helpdesk tickets: emails about a leaver's IT clearance item too

Revision ID: c3f9a1d7e2b4
Revises: b8e4a2c9d6f5
Create Date: 2026-12-22

The exit checklist raises one CGB Helpdesk ticket per IT item, as onboarding
does per IT task. A message on such a ticket belongs to the clearance item, so
`ticket_emails` gains `clearance_item_id` and `task_id` may be empty; every row
names exactly one of the two. Going back drops the exit items' messages, which
the old table had no room for.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "c3f9a1d7e2b4"
down_revision: str | None = "b8e4a2c9d6f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ticket_emails",
        sa.Column(
            "clearance_item_id",
            UUID(as_uuid=True),
            sa.ForeignKey("clearance_items.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_index("ix_ticket_emails_clearance_item_id", "ticket_emails", ["clearance_item_id"])
    op.alter_column("ticket_emails", "task_id", nullable=True)
    op.create_check_constraint(
        "ck_ticket_emails_one_subject",
        "ticket_emails",
        "num_nonnulls(task_id, clearance_item_id) = 1",
    )


def downgrade() -> None:
    op.drop_constraint("ck_ticket_emails_one_subject", "ticket_emails", type_="check")
    op.execute("DELETE FROM ticket_emails WHERE task_id IS NULL")
    op.alter_column("ticket_emails", "task_id", nullable=False)
    op.drop_index("ix_ticket_emails_clearance_item_id", table_name="ticket_emails")
    op.drop_column("ticket_emails", "clearance_item_id")
