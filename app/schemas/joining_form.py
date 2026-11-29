"""Joining forms: templates HR keeps, forms sent to new joiners, and what they sent back."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

JoiningRequestState = Literal["sent", "expired", "submitted", "added", "cancelled"]


class JoiningField(BaseModel):
    key: str
    label: str
    type: str
    section: str
    required: bool = False
    options: list[str] = Field(default_factory=list)
    saves_to: str | None = None
    help: str | None = None


class JoiningTarget(BaseModel):
    """A part of the employee record a field's answer can fill."""

    key: str
    label: str
    group: str
    type: str
    options: list[str]
    #: Several fields may fill it (a document category); otherwise one field.
    many: bool


class JoiningTemplateWrite(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=160)
    intro: str | None = Field(default=None, max_length=2000)
    #: Checked by `joining_fields.normalise_fields`, which says what is wrong.
    fields: list[dict[str, Any]] = Field(min_length=1, max_length=150)
    is_default: bool = False
    active: bool = True


class JoiningTemplateRead(BaseModel):
    id: uuid.UUID
    name: str
    intro: str | None
    fields: list[JoiningField]
    field_count: int
    #: How many fields fill a part of the employee record.
    mapped_count: int
    is_default: bool
    active: bool
    updated_at: datetime


class JoiningSend(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    #: Null sends the workspace's default joining form.
    template_id: uuid.UUID | None = None
    candidate_email: EmailStr
    candidate_name: str | None = Field(default=None, max_length=255)
    #: The AnytimeHire Candidate ID, when HR picked the person there.
    candidate_code: str | None = Field(default=None, max_length=32)
    cc_emails: list[EmailStr] = Field(default_factory=list, max_length=10)

    @field_validator("candidate_name", "candidate_code", mode="before")
    @classmethod
    def _blank(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


class JoiningRequestRead(BaseModel):
    id: uuid.UUID
    form_name: str
    candidate_name: str | None
    candidate_email: str
    candidate_code: str | None
    cc_emails: list[str]
    state: JoiningRequestState
    sent_at: datetime
    send_count: int
    expires_at: datetime
    submitted_at: datetime | None
    added_at: datetime | None
    employee_id: uuid.UUID | None
    employee_code: str | None = None
    sent_by: str | None = None
    #: How many documents came with it (still here, or moved to the record).
    document_count: int = 0


class JoiningSent(JoiningRequestRead):
    """After a send or resend: whether the email went, and the link for HR to
    pass on themselves when it did not (no mail relay set up)."""

    emailed: bool
    link: str | None


class JoiningFileRead(BaseModel):
    index: int
    file_name: str
    size: int
    mime_type: str


class JoiningAnswer(BaseModel):
    key: str
    label: str
    section: str
    type: str
    saves_to: str | None
    #: As shown to a person: a state's name, "Yes" for a ticked box.
    value: str | None
    files: list[JoiningFileRead] = Field(default_factory=list)


class JoiningRequestDetail(JoiningRequestRead):
    answers: list[JoiningAnswer]


class JoiningPrefill(BaseModel):
    """What the Add employee form starts with from a form someone sent."""

    request_id: uuid.UUID
    candidate_code: str | None
    first_name: str | None
    last_name: str | None
    date_of_birth: date | None
    gender: str | None
    phone: str | None
    personal_email: str | None
    #: What else is copied onto the record when the joiner is added.
    copies: list[str]
    documents: int


class JoiningPublicForm(BaseModel):
    """What the link shows the person. Never their earlier answers."""

    state: Literal["open", "submitted", "expired", "cancelled", "added"]
    company_name: str
    logo_url: str | None
    form_name: str
    intro: str | None
    candidate_name: str | None
    candidate_email: str
    expires_at: datetime
    submitted_at: datetime | None
    fields: list[JoiningField]
    #: The largest file accepted, in bytes.
    max_file_bytes: int
    max_files_per_field: int
