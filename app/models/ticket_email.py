"""The emails people send each other from a linked helpdesk ticket.

The ticket itself lives in the helpdesk and is never copied here. This row is
AskMiraa's own: one message about the work a ticket was raised for (a joiner's
onboarding task or a leaver's IT clearance item, exactly one of them), who wrote
it, who it went to, its files, and whether the email went out.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDMixin


class TicketEmail(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """One message of the conversation about a ticket's task or clearance item."""

    __tablename__ = "ticket_emails"
    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(task_id, clearance_item_id) = 1", name="ck_ticket_emails_one_subject"
        ),
    )

    #: A joiner's onboarding task, when onboarding raised the ticket.
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("onboarding_tasks.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    #: A leaver's IT clearance item, when the exit checklist raised the ticket.
    clearance_item_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("clearance_items.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    #: The ticket's id in the helpdesk.
    ticket_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False, index=True)

    sent_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    message: Mapped[str] = mapped_column(Text, nullable=False)
    #: [{"key", "name", "size", "mime_type"}]
    files: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )

    to_name: Mapped[str] = mapped_column(String(255), nullable=False)
    to_email: Mapped[str] = mapped_column(String(320), nullable=False)
    cc_emails: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    #: Set once a mail server took it; until then `email_error` says why not.
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    email_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: The note left on the ticket's conversation, so the page shows it once.
    helpdesk_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
