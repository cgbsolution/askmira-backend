"""Joining forms: the details a new joiner sends HR before day one, from a link.

`JoiningFormTemplate` is the form HR keeps under Documents → Templates: its
fields, each with a label, a type, whether it is required, and which part of
the employee record the answer fills (`saves_to`, from
`app.services.onboarding.joining_fields.CATALOGUE`).

`JoiningFormRequest` is one form sent to one person's email. It keeps a copy of
the fields as they were when it was sent, so editing the template later never
changes a form somebody is halfway through. The link's token is stored only as
its SHA-256. Once submitted it holds the answers — encrypted at rest, because
they carry bank, PAN and Aadhaar numbers — and the storage keys of any files.
Adding the person as a joiner copies the answers onto their record and moves
the files into their document vault; the request then names that employee.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDMixin
from app.models.types import EncryptedText


class JoiningFormStatus(str, enum.Enum):
    #: Emailed; the person has not sent it back yet (or the link expired).
    SENT = "sent"
    #: Sent back: the answers are here, waiting for HR to add the person.
    SUBMITTED = "submitted"
    #: HR added the person as a joiner from it.
    ADDED = "added"
    #: HR withdrew it; the link no longer opens.
    CANCELLED = "cancelled"


class JoiningFormTemplate(Base, UUIDMixin, TenantMixin, TimestampMixin):
    __tablename__ = "joining_form_templates"

    name: Mapped[str] = mapped_column(String(160), nullable=False)
    #: Shown at the top of the form, above the first section.
    intro: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The fields, in order. Shape: `app.schemas.joining_form.JoiningField`.
    fields: Mapped[list] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    #: The form a new send starts with. At most one per workspace.
    is_default: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class JoiningFormRequest(Base, UUIDMixin, TenantMixin, TimestampMixin):
    __tablename__ = "joining_form_requests"
    __table_args__ = (
        Index("ix_joining_form_requests_tenant_email", "tenant_id", "candidate_email"),
    )

    template_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("joining_form_templates.id", ondelete="SET NULL"),
        nullable=True,
    )
    #: The form as it was sent: name, intro and fields.
    form_name: Mapped[str] = mapped_column(String(160), nullable=False)
    intro: Mapped[str | None] = mapped_column(Text, nullable=True)
    fields: Mapped[list] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )

    candidate_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: Lower-cased. Where the link went.
    candidate_email: Mapped[str] = mapped_column(String(320), nullable=False)
    #: The AnytimeHire Candidate ID (CAND-00042) when HR picked the person there.
    candidate_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: Who also gets the answers by email when the person sends the form.
    cc_emails: Mapped[list] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )

    #: SHA-256 of the link's token; the token itself is only ever in the email.
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default=JoiningFormStatus.SENT.value, nullable=False, index=True
    )

    #: JSON of `{field key: answer}`, encrypted. Null until sent back.
    answers: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    #: `{field key: {storage_key, file_name, size, mime_type}}` for uploads.
    #: A file moved into the joiner's vault loses its entry here.
    files: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    employee_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("employees.id", ondelete="SET NULL"), nullable=True
    )
    added_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    sent_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    last_sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    send_count: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1"), nullable=False
    )
