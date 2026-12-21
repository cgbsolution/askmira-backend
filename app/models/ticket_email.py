"""The emails people send each other from a linked helpdesk ticket.

The ticket itself lives in the helpdesk and is never copied here. This row is
AskMiraa's own: one message about the onboarding task a ticket was raised for,
who wrote it, who it went to, its files, and whether the email went out.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDMixin


class TicketEmail(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """One message of the conversation about a ticket's onboarding task."""

    __tablename__ = "ticket_emails"

    task_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("onboarding_tasks.id", ondelete="CASCADE"),
        nullable=False,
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
