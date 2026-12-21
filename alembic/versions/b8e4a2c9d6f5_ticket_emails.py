"""Helpdesk tickets: a conversation by email, not one completion

Revision ID: b8e4a2c9d6f5
Revises: a7d3f1b8c5e4
Create Date: 2026-12-21

`ticket_completions` held one message per task. It becomes `ticket_emails`, any
number per task; the rows in it stay. Whether the task is done is the task's own
status. Going back keeps each task's first message, the only one the old table
had room for.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b8e4a2c9d6f5"
down_revision: str | None = "a7d3f1b8c5e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("uq_ticket_completion_task", "ticket_completions", type_="unique")
    op.rename_table("ticket_completions", "ticket_emails")
    op.alter_column("ticket_emails", "completed_by_user_id", new_column_name="sent_by_user_id")
    for column in ("tenant_id", "ticket_id"):
        op.execute(
            f"ALTER INDEX ix_ticket_completions_{column} RENAME TO ix_ticket_emails_{column}"
        )
    op.create_index("ix_ticket_emails_task_id", "ticket_emails", ["task_id"])


def downgrade() -> None:
    op.execute(
        "DELETE FROM ticket_emails later USING ticket_emails earlier "
        "WHERE later.task_id = earlier.task_id "
        "AND (later.created_at, later.id) > (earlier.created_at, earlier.id)"
    )
    op.drop_index("ix_ticket_emails_task_id", table_name="ticket_emails")
    for column in ("tenant_id", "ticket_id"):
        op.execute(
            f"ALTER INDEX ix_ticket_emails_{column} RENAME TO ix_ticket_completions_{column}"
        )
    op.alter_column("ticket_emails", "sent_by_user_id", new_column_name="completed_by_user_id")
    op.rename_table("ticket_emails", "ticket_completions")
    op.create_unique_constraint("uq_ticket_completion_task", "ticket_completions", ["task_id"])
