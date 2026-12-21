"""Helpdesk tickets: finishing a task with a message, files and an email to HR

Revision ID: a7d3f1b8c5e4
Revises: c8e2f4a6b9d1
Create Date: 2026-12-21

One new table. Nothing existing changes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "a7d3f1b8c5e4"
down_revision: str | None = "c8e2f4a6b9d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID = postgresql.UUID(as_uuid=True)
_LIST = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.create_table(
        "ticket_completions",
        sa.Column("task_id", _UUID, nullable=False),
        sa.Column("ticket_id", _UUID, nullable=False),
        sa.Column("completed_by_user_id", _UUID, nullable=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("files", _LIST, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("to_name", sa.String(length=255), nullable=False),
        sa.Column("to_email", sa.String(length=320), nullable=False),
        sa.Column("cc_emails", _LIST, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("emailed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("email_error", sa.Text(), nullable=True),
        sa.Column("helpdesk_message_id", sa.String(length=64), nullable=True),
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["task_id"], ["onboarding_tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["completed_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id", name="uq_ticket_completion_task"),
    )
    op.create_index("ix_ticket_completions_tenant_id", "ticket_completions", ["tenant_id"])
    op.create_index("ix_ticket_completions_ticket_id", "ticket_completions", ["ticket_id"])


def downgrade() -> None:
    op.drop_table("ticket_completions")
