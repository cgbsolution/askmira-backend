"""Joining forms: HR emails a link, the new joiner fills in their details, HR adds them.

**Templates** live under Documents → Templates. Every workspace starts with one,
the standard Indian joining form (`joining_fields.DEFAULT_TEMPLATE`); HR adds,
removes and reorders its fields there. Each field can name the part of the
employee record its answer fills.

**Sending** creates a request: a copy of the form as it is now, a random token
(only its SHA-256 is kept) and the people copied on the answers. The email
carries the link `<portal>/joining/<token>`; it opens without a login for 2
days (LINK_DAYS). Sending again makes a new token, so an older email's link stops working.

**The link** (`public_form`, `submit`) shows the form and takes the answers.
GET changes nothing (mail scanners open links). The answers are checked as the
record would check them — PAN, IFSC, PIN code, a date of birth in the past —
so the person fixes them there. They are stored encrypted; files go through
the same type check and compression as every other upload. Once sent, the
people copied (and the HR person who sent the form) get the answers by email.

**Adding the joiner** (`apply_to_joiner`, called from
`onboarding.joiners.add_joiner`) copies the answers onto the new record in the
same transaction — personal details, addresses, emergency contact, education,
previous employment, PAN/UAN/ESI, the salary account — and moves the files into
their document vault. Name, date of birth, gender, phone and personal email go
through the Add employee form instead (`prefill`), where HR sees and can
correct them first.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import secrets
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException, Request, UploadFile, status
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.core import permissions
from app.core.deps import tenant_scoped
from app.models.audit import AuditAction
from app.models.employee import Employee, EmployeeDocument, EmployeeProfile
from app.models.joining_form import JoiningFormRequest, JoiningFormStatus, JoiningFormTemplate
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.employee_profile import (
    Address,
    Addresses,
    BankAccountDetails,
    BankAccountWrite,
    Education,
    EducationLevel,
    EmergencyContact,
    FamilyMember,
    PersonalDetails,
    PreviousEmployment,
    ProfileSection,
    Relationship,
    StatutoryDetails,
    StatutoryWrite,
)
from app.schemas.joining_form import JoiningSend, JoiningTemplateWrite
from app.services import audit, uploads
from app.services import employee_profile as profiles
from app.services.hiring.public_guard import Limit, throttle
from app.services.notifications import email_brand
from app.services.notifications.dispatch import register_event
from app.services.notifications.email_layout import EmailAction
from app.services.onboarding import joining_fields as catalogue
from app.services.onboarding.rules import india_today
from app.services.storage import get_storage
from app.services.storage.base import StorageError
from app.services.storage.sniff import FileRejectedError

__all__ = [
    "INVITE_EVENT",
    "SUBMITTED_EVENT",
    "apply_to_joiner",
    "cancel",
    "delete",
    "detail",
    "email_invite",
    "email_submitted",
    "file_download",
    "get_template",
    "link_for",
    "list_requests",
    "list_templates",
    "prefill",
    "public_form",
    "remove_files",
    "resend",
    "save_template",
    "send",
    "submit",
    "targets",
]

logger = logging.getLogger("askmira.joining_forms")

LINK_DAYS = 2
MAX_FILES_PER_FORM = 40
READ_LIMIT = Limit("joining_form_read", 120, 600)
SUBMIT_LIMIT = Limit("joining_form_submit", 10, 600)
_NAMESPACE = "joining-forms"

INVITE_EVENT = "onboarding.joining_form.invite"
SUBMITTED_EVENT = "onboarding.joining_form.submitted"

register_event(
    INVITE_EVENT,
    "Your joining form for {company_name}",
    "Hello {candidate_name},\n\n"
    "Welcome to {company_name}! Please fill in your joining details — personal details, "
    "address, bank account, PF and ESI numbers — and attach the documents asked for, using "
    "the button below. You do not need to sign in.\n\n"
    "The link works until {expires_on}. If it has expired, ask HR to send it again.",
)
register_event(
    SUBMITTED_EVENT,
    "{candidate_name} sent their joining form",
    "{candidate_name} ({candidate_email}) filled in the {form_name} on {submitted_on}.\n\n"
    "Add them from Onboarding → Joining forms → Add as joiner: their details fill the "
    "form for you.\n\n{answers}",
)


def _unprocessable(detail: Any) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _gone(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_410_GONE, detail=detail)


def _now() -> datetime:
    return datetime.now(UTC)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ═══════════════════════════════════════════════════════════════════════════
# Templates
# ═══════════════════════════════════════════════════════════════════════════


def targets() -> list[dict[str, Any]]:
    return [
        {
            "key": target.key,
            "label": target.label,
            "group": target.group,
            "type": target.type,
            "options": target.options,
            "many": target.many,
        }
        for target in catalogue.CATALOGUE.values()
    ]


def _template_read(row: JoiningFormTemplate) -> dict[str, Any]:
    fields = list(row.fields or [])
    return {
        "id": row.id,
        "name": row.name,
        "intro": row.intro,
        "fields": fields,
        "field_count": len(fields),
        "mapped_count": sum(1 for f in fields if f.get("saves_to")),
        "is_default": row.is_default,
        "active": row.active,
        "updated_at": row.updated_at,
    }


#: Fingerprints of earlier standard forms (see `_fingerprint`). A workspace whose
#: standard form still matches one exactly, so HR never edited it, is moved to
#: the current one. An edited form is left as HR made it. Forms already sent
#: keep the questions they were sent with.
_EARLIER_DEFAULTS = {
    "525c29504c6acd04a0a1d0260723ddc58e895a4d11ca45a8067a3bbac8b631b6": (
        "before Dec 2026 (62 fields)"
    ),
    "0ee6e24693ed60ceb8a096e0dfc1ab816f7405f672a75dc9295c269eecdd1acc": (
        "with ten steps (56 fields)"
    ),
}


def _fingerprint(fields: Any) -> str:
    text = json.dumps(fields, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


async def _upgrade_default(session: AsyncSession, user: User) -> None:
    """Move an unedited standard form to the current standard questions."""
    rows = await session.scalars(
        tenant_scoped(select(JoiningFormTemplate), JoiningFormTemplate, user).where(
            JoiningFormTemplate.is_default.is_(True)
        )
    )
    for row in rows:
        was = _EARLIER_DEFAULTS.get(_fingerprint(row.fields))
        if was is None:
            continue
        row.fields = catalogue.normalise_fields(catalogue.DEFAULT_TEMPLATE["fields"])
        await session.flush()
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            action=AuditAction.UPDATE,
            entity_type="joining_form_template",
            entity_id=row.id,
            actor=user,
            summary=(
                f"Updated the standard joining form from the version {was} "
                f"({len(row.fields)} fields)"
            ),
        )


async def _ensure_default(session: AsyncSession, user: User) -> None:
    """The standard joining form, installed the first time HR looks."""
    count = await session.scalar(
        tenant_scoped(select(func.count(JoiningFormTemplate.id)), JoiningFormTemplate, user)
    )
    if count:
        await _upgrade_default(session, user)
        return
    # Two first looks at once must not install it twice.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"joining-form-default:{user.tenant_id}"},
    )
    count = await session.scalar(
        tenant_scoped(select(func.count(JoiningFormTemplate.id)), JoiningFormTemplate, user)
    )
    if count:
        return
    default = catalogue.DEFAULT_TEMPLATE
    row = JoiningFormTemplate(
        tenant_id=user.tenant_id,
        name=default["name"],
        intro=default["intro"],
        fields=catalogue.normalise_fields(default["fields"]),
        is_default=True,
        active=True,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="joining_form_template",
        entity_id=row.id,
        actor=user,
        summary=f"Installed the standard joining form ({len(row.fields)} fields)",
    )


async def list_templates(
    session: AsyncSession, user: User, *, include_inactive: bool = False
) -> list[dict[str, Any]]:
    """Every joining form; the first look installs the standard one. Caller commits."""
    permissions.require_hr(user, detail="Joining forms are HR's.")
    await _ensure_default(session, user)
    stmt = tenant_scoped(select(JoiningFormTemplate), JoiningFormTemplate, user)
    if not include_inactive:
        stmt = stmt.where(JoiningFormTemplate.active.is_(True))
    rows = (
        await session.scalars(
            stmt.order_by(JoiningFormTemplate.is_default.desc(), JoiningFormTemplate.name)
        )
    ).all()
    return [_template_read(row) for row in rows]


async def _template(
    session: AsyncSession, user: User, template_id: uuid.UUID
) -> JoiningFormTemplate:
    row = await session.scalar(
        tenant_scoped(
            select(JoiningFormTemplate).where(JoiningFormTemplate.id == template_id),
            JoiningFormTemplate,
            user,
        )
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Joining form not found")
    return row


async def get_template(session: AsyncSession, user: User, template_id: uuid.UUID) -> dict[str, Any]:
    permissions.require_hr(user, detail="Joining forms are HR's.")
    return _template_read(await _template(session, user, template_id))


async def save_template(
    session: AsyncSession,
    user: User,
    payload: JoiningTemplateWrite,
    *,
    template_id: uuid.UUID | None = None,
    request: Request | None = None,
) -> JoiningFormTemplate:
    """Create a joining form, or change one. Forms already sent keep their copy."""
    permissions.require_hr(user, detail="Joining forms are HR's.")
    try:
        fields = catalogue.normalise_fields(payload.fields)
    except catalogue.FieldsError as exc:
        raise _unprocessable(str(exc)) from exc
    if payload.is_default and not payload.active:
        raise _unprocessable("The default joining form has to be in use. Switch it on first.")
    if template_id is None:
        row = JoiningFormTemplate(tenant_id=user.tenant_id, created_by_user_id=user.id)
        session.add(row)
    else:
        row = await _template(session, user, template_id)
    row.name = payload.name.strip()
    row.intro = (payload.intro or "").strip() or None
    row.fields = fields
    row.active = payload.active
    row.is_default = payload.is_default
    await session.flush()
    if payload.is_default:
        others = (
            await session.scalars(
                tenant_scoped(
                    select(JoiningFormTemplate).where(
                        JoiningFormTemplate.id != row.id,
                        JoiningFormTemplate.is_default.is_(True),
                    ),
                    JoiningFormTemplate,
                    user,
                )
            )
        ).all()
        for other in others:
            other.is_default = False
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE if template_id is None else AuditAction.UPDATE,
        entity_type="joining_form_template",
        entity_id=row.id,
        actor=user,
        changes={
            "name": row.name,
            "fields": len(fields),
            "default": row.is_default,
            "active": row.active,
        },
        summary=f"{'Created' if template_id is None else 'Changed'} the joining form “{row.name}”",
        request=request,
    )
    return row


# ═══════════════════════════════════════════════════════════════════════════
# Forms sent
# ═══════════════════════════════════════════════════════════════════════════


def _state(row: JoiningFormRequest, now: datetime | None = None) -> str:
    if row.status == JoiningFormStatus.SENT.value and row.expires_at <= (now or _now()):
        return "expired"
    return row.status


def _file_entries(row: JoiningFormRequest) -> dict[str, list[dict[str, Any]]]:
    return {key: list(items or []) for key, items in (row.files or {}).items()}


async def _reads(
    session: AsyncSession, user: User, rows: list[JoiningFormRequest]
) -> list[dict[str, Any]]:
    employee_ids = {row.employee_id for row in rows if row.employee_id}
    codes: dict[uuid.UUID, str] = {}
    if employee_ids:
        codes = {
            id_: code
            for id_, code in (
                await session.execute(
                    tenant_scoped(
                        select(Employee.id, Employee.employee_code).where(
                            Employee.id.in_(employee_ids)
                        ),
                        Employee,
                        user,
                    )
                )
            ).all()
        }
    sender_ids = {row.sent_by_user_id for row in rows if row.sent_by_user_id}
    senders: dict[uuid.UUID, str] = {}
    if sender_ids:
        for sender in (
            await session.scalars(
                tenant_scoped(select(User).where(User.id.in_(sender_ids)), User, user)
            )
        ).all():
            senders[sender.id] = sender.full_name or sender.email
    now = _now()
    out = []
    for row in rows:
        # Documents still held here; once the joiner is added they are in the vault.
        documents = sum(len(items) for items in _file_entries(row).values())
        out.append(
            {
                "id": row.id,
                "form_name": row.form_name,
                "candidate_name": row.candidate_name,
                "candidate_email": row.candidate_email,
                "candidate_code": row.candidate_code,
                "cc_emails": list(row.cc_emails or []),
                "state": _state(row, now),
                "sent_at": row.last_sent_at,
                "send_count": row.send_count,
                "expires_at": row.expires_at,
                "submitted_at": row.submitted_at,
                "added_at": row.added_at,
                "employee_id": row.employee_id,
                "employee_code": codes.get(row.employee_id) if row.employee_id else None,
                "sent_by": senders.get(row.sent_by_user_id) if row.sent_by_user_id else None,
                "document_count": documents,
            }
        )
    return out


async def list_requests(
    session: AsyncSession, user: User, *, state: str | None = None
) -> list[dict[str, Any]]:
    """Every form sent, newest first; with `state="submitted"`, only those sent back.

    The answers are left unloaded: the list never shows them, and each one is
    decrypted on load (bank, PAN and Aadhaar numbers), which is wasted work for
    a list Add employees asks for every time it opens.
    """
    permissions.require_hr(user, detail="Joining forms are HR's.")
    stmt = tenant_scoped(select(JoiningFormRequest), JoiningFormRequest, user).options(
        defer(JoiningFormRequest.answers)
    )
    if state == JoiningFormStatus.SUBMITTED.value:
        stmt = stmt.where(JoiningFormRequest.status == JoiningFormStatus.SUBMITTED.value)
    rows = (await session.scalars(stmt.order_by(JoiningFormRequest.last_sent_at.desc()))).all()
    return await _reads(session, user, list(rows))


async def _request_row(
    session: AsyncSession, user: User, request_id: uuid.UUID
) -> JoiningFormRequest:
    row = await session.scalar(
        tenant_scoped(
            select(JoiningFormRequest).where(JoiningFormRequest.id == request_id),
            JoiningFormRequest,
            user,
        )
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Joining form not found")
    return row


async def read_one(session: AsyncSession, user: User, row: JoiningFormRequest) -> dict[str, Any]:
    return (await _reads(session, user, [row]))[0]


def link_for(token: str) -> str | None:
    base = email_brand.portal_url()
    return f"{base.rstrip('/')}/joining/{token}" if base else None


async def send(
    session: AsyncSession, user: User, payload: JoiningSend, *, request: Request | None = None
) -> tuple[JoiningFormRequest, str]:
    """A form to one person's email. Returns the row and the link's token. Caller
    commits, then emails (`email_invite`)."""
    permissions.require_hr(user, detail="Only HR sends joining forms.")
    await _ensure_default(session, user)
    if payload.template_id is not None:
        template = await _template(session, user, payload.template_id)
        if not template.active:
            raise _unprocessable(f"“{template.name}” is switched off. Switch it on to send it.")
    else:
        template = await session.scalar(
            tenant_scoped(
                select(JoiningFormTemplate).where(
                    JoiningFormTemplate.is_default.is_(True),
                    JoiningFormTemplate.active.is_(True),
                ),
                JoiningFormTemplate,
                user,
            )
        )
        if template is None:
            raise _unprocessable("Choose which joining form to send.")

    email = str(payload.candidate_email).strip().lower()
    if await session.scalar(
        tenant_scoped(
            select(func.count(Employee.id)).where(func.lower(Employee.work_email) == email),
            Employee,
            user,
        )
    ):
        raise _conflict(f"{email} is already someone's work email in the directory.")
    open_rows = (
        await session.scalars(
            tenant_scoped(
                select(JoiningFormRequest).where(
                    JoiningFormRequest.candidate_email == email,
                    JoiningFormRequest.status.in_(
                        [JoiningFormStatus.SENT.value, JoiningFormStatus.SUBMITTED.value]
                    ),
                ),
                JoiningFormRequest,
                user,
            )
        )
    ).all()
    for existing in open_rows:
        state = _state(existing)
        if state == "submitted":
            raise _conflict(
                f"{email} already sent a joining form. Add them from it, or delete it first."
            )
        if state == "sent":
            raise _conflict(
                f"A joining form is already waiting for {email}. Send it again from the list."
            )

    cc: list[str] = []
    for address in payload.cc_emails:
        clean = str(address).strip().lower()
        if clean and clean != email and clean not in cc:
            cc.append(clean)

    token = secrets.token_urlsafe(32)
    now = _now()
    row = JoiningFormRequest(
        tenant_id=user.tenant_id,
        template_id=template.id,
        form_name=template.name,
        intro=template.intro,
        fields=list(template.fields or []),
        candidate_name=(payload.candidate_name or "").strip() or None,
        candidate_email=email,
        candidate_code=(payload.candidate_code or "").strip().upper() or None,
        cc_emails=cc,
        token_hash=_hash(token),
        expires_at=now + timedelta(days=LINK_DAYS),
        status=JoiningFormStatus.SENT.value,
        files={},
        sent_by_user_id=user.id,
        last_sent_at=now,
        send_count=1,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="joining_form_request",
        entity_id=row.id,
        actor=user,
        changes={"form": row.form_name, "to": email, "cc": cc},
        summary=f"Sent the joining form “{row.form_name}” to {email}",
        request=request,
    )
    return row, token


async def resend(
    session: AsyncSession, user: User, request_id: uuid.UUID, *, request: Request | None = None
) -> tuple[JoiningFormRequest, str]:
    """A new link (the old one stops working) and LINK_DAYS (2) more days."""
    permissions.require_hr(user, detail="Only HR sends joining forms.")
    row = await _request_row(session, user, request_id)
    if _state(row) not in {"sent", "expired"}:
        raise _conflict("This form has already been sent back, added or withdrawn.")
    token = secrets.token_urlsafe(32)
    now = _now()
    row.token_hash = _hash(token)
    row.expires_at = now + timedelta(days=LINK_DAYS)
    row.last_sent_at = now
    row.send_count = (row.send_count or 1) + 1
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="joining_form_request",
        entity_id=row.id,
        actor=user,
        changes={"resent": row.send_count},
        summary=f"Sent the joining form to {row.candidate_email} again",
        request=request,
    )
    return row, token


async def cancel(
    session: AsyncSession, user: User, request_id: uuid.UUID, *, request: Request | None = None
) -> JoiningFormRequest:
    permissions.require_hr(user, detail="Only HR withdraws joining forms.")
    row = await _request_row(session, user, request_id)
    if _state(row) not in {"sent", "expired", "submitted"}:
        raise _conflict("This form has already been added or withdrawn.")
    row.status = JoiningFormStatus.CANCELLED.value
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="joining_form_request",
        entity_id=row.id,
        actor=user,
        changes={"status": row.status},
        summary=f"Withdrew the joining form sent to {row.candidate_email}",
        request=request,
    )
    return row


async def delete(
    session: AsyncSession, user: User, request_id: uuid.UUID, *, request: Request | None = None
) -> list[str]:
    """Remove a form and its answers. Returns the files to delete after commit.

    Documents already moved into a joiner's vault stay there.
    """
    permissions.require_hr(user, detail="Only HR deletes joining forms.")
    row = await _request_row(session, user, request_id)
    keys = [
        item["storage_key"]
        for items in _file_entries(row).values()
        for item in items
        if item.get("storage_key")
    ]
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.DELETE,
        entity_type="joining_form_request",
        entity_id=row.id,
        actor=user,
        changes={"to": row.candidate_email, "state": _state(row), "files": len(keys)},
        summary=f"Deleted the joining form sent to {row.candidate_email}",
        request=request,
    )
    await session.delete(row)
    return keys


async def remove_files(keys: list[str]) -> None:
    """Best effort, after commit: a file left behind is only storage."""
    storage = get_storage()
    for key in keys:
        try:
            await storage.delete(key)
        except Exception:
            logger.warning("Joining form file %s was not deleted", key, exc_info=True)


def _answers(row: JoiningFormRequest) -> dict[str, Any]:
    if not row.answers:
        return {}
    try:
        value = json.loads(row.answers)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _shown(spec: dict[str, Any], value: Any) -> str | None:
    if value is None or value == "":
        return None
    if spec.get("type") == "consent":
        return "Yes" if value is True else None
    if spec.get("type") == "state":
        return catalogue.state_name(str(value))
    if spec.get("type") == "date":
        with contextlib.suppress(ValueError):
            return date.fromisoformat(str(value)).strftime("%d %b %Y")
    return str(value)


async def detail(session: AsyncSession, user: User, request_id: uuid.UUID) -> dict[str, Any]:
    """The form with every answer, for HR. Reading it is audited: it holds
    bank, PAN and Aadhaar numbers."""
    permissions.require_hr(user, detail="Joining forms are HR's.")
    row = await _request_row(session, user, request_id)
    answers = _answers(row)
    files = _file_entries(row)
    if answers:
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            action=AuditAction.SENSITIVE_READ,
            entity_type="joining_form_request",
            entity_id=row.id,
            actor=user,
            summary=f"Read the joining form {row.candidate_email} sent",
        )
    out = await read_one(session, user, row)
    out["answers"] = [
        {
            "key": spec["key"],
            "label": spec["label"],
            "section": spec.get("section") or "Details",
            "type": spec.get("type") or "text",
            "saves_to": spec.get("saves_to"),
            "value": _shown(spec, answers.get(spec["key"])),
            "files": [
                {
                    "index": index,
                    "file_name": item.get("file_name") or "document",
                    "size": int(item.get("size") or 0),
                    "mime_type": item.get("mime_type") or "application/octet-stream",
                }
                for index, item in enumerate(files.get(spec["key"], []))
            ],
        }
        for spec in row.fields or []
    ]
    return out


async def file_download(
    session: AsyncSession, user: User, request_id: uuid.UUID, key: str, index: int
) -> tuple[str, str, bytes]:
    permissions.require_hr(user, detail="Joining forms are HR's.")
    row = await _request_row(session, user, request_id)
    items = _file_entries(row).get(key, [])
    if not 0 <= index < len(items):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That document is not on this form (it may have moved to the joiner's record).",
        )
    item = items[index]
    data = await get_storage().get(item["storage_key"])
    if data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The file is missing.")
    return item.get("file_name") or "document", item.get("mime_type") or "application/pdf", data


def _by_target(row: JoiningFormRequest) -> dict[str, Any]:
    answers = _answers(row)
    out: dict[str, Any] = {}
    for spec in row.fields or []:
        target = spec.get("saves_to")
        if target and spec.get("type") != "file" and spec["key"] in answers:
            out[target] = answers[spec["key"]]
    return out


def _split_name(full: str | None) -> tuple[str | None, str | None]:
    words = (full or "").split()
    if not words:
        return None, None
    if len(words) == 1:
        return words[0], None
    return " ".join(words[:-1]), words[-1]


async def prefill(session: AsyncSession, user: User, request_id: uuid.UUID) -> dict[str, Any]:
    """What the Add employee form starts with, and what else will be copied."""
    permissions.require_hr(user, detail="Joining forms are HR's.")
    row = await _request_row(session, user, request_id)
    state = _state(row)
    if state != "submitted":
        raise _conflict(
            {
                "added": "This form was already used to add the joiner.",
                "cancelled": "This form was withdrawn.",
            }.get(state, "The joiner has not sent this form back yet.")
        )
    values = _by_target(row)
    first, last = values.get("first_name"), values.get("last_name")
    if values.get("full_name") and not first:
        first, last = _split_name(values["full_name"])
    gender_label = values.get("gender")
    gender = catalogue.CATALOGUE["gender"].value_of(gender_label) if gender_label else None
    built, skipped = _profile_sections(values, "")
    copies = list(built.labels)
    if built.statutory is not None:
        copies.append("PAN, Aadhaar, UAN and ESI numbers given")
    if built.bank is not None:
        copies.append("Salary bank account")
    documents = sum(len(items) for items in _file_entries(row).values())
    return {
        "request_id": row.id,
        "candidate_code": row.candidate_code,
        "first_name": first,
        "last_name": last,
        "date_of_birth": values.get("date_of_birth"),
        "gender": gender,
        "phone": values.get("phone"),
        "personal_email": values.get("personal_email") or row.candidate_email,
        "copies": copies + [f"Not copied: {note}" for note in skipped],
        "documents": documents,
    }


# ── From answers to the record ─────────────────────────────────────────────


class _Built(SimpleNamespace):
    sections: dict[ProfileSection, Any]
    labels: list[str]
    statutory: StatutoryDetails | None
    bank: BankAccountDetails | None


def _address(values: dict[str, Any], prefix: str) -> Address | None:
    street = str(values.get(f"{prefix}.line1") or "").strip()
    if not street:
        return None
    return Address(
        line1=street[:255],
        line2=street[255:510] or None,
        city=values.get(f"{prefix}.city"),
        state_code=values.get(f"{prefix}.state"),
        pincode=values.get(f"{prefix}.pincode"),
    )


def _profile_sections(values: dict[str, Any], holder: str) -> tuple[_Built, list[str]]:
    """The profile sections the answers make, and what could not be made."""
    built = _Built(sections={}, labels=[], statutory=None, bank=None)
    skipped: list[str] = []

    def attempt(label: str, make) -> Any:
        try:
            return make()
        except (ValidationError, ValueError) as exc:
            reason = exc.errors()[0]["msg"] if isinstance(exc, ValidationError) else str(exc)
            skipped.append(f"{label} ({reason.removeprefix('Value error, ')})")
            return None

    choice = catalogue.CATALOGUE
    personal = {
        key: values[key]
        for key in ("father_name", "spouse_name", "nationality", "alternate_phone")
        if values.get(key)
    }
    if values.get("marital_status"):
        personal["marital_status"] = choice["marital_status"].value_of(values["marital_status"])
    if values.get("blood_group"):
        personal["blood_group"] = values["blood_group"]
    if personal:
        made = attempt("Personal details", lambda: PersonalDetails(**personal))
        if made is not None:
            built.sections[ProfileSection.PERSONAL] = made
            built.labels.append("Personal details")

    current = attempt("Current address", lambda: _address(values, "current_address"))
    permanent = attempt("Permanent address", lambda: _address(values, "permanent_address"))
    if current or permanent:
        made = attempt(
            "Addresses", lambda: Addresses(current=current or permanent, permanent=permanent)
        )
        if made is not None:
            built.sections[ProfileSection.ADDRESSES] = made
            built.labels.append("Addresses")

    if values.get("emergency_contact.name"):
        relation = values.get("emergency_contact.relationship")
        made = attempt(
            "Emergency contact",
            lambda: EmergencyContact(
                name=values["emergency_contact.name"],
                relationship=Relationship(
                    choice["emergency_contact.relationship"].value_of(relation)
                    if relation
                    else "other"
                ),
                phone=values.get("emergency_contact.phone"),
                is_primary=True,
            ),
        )
        if made is not None:
            built.sections[ProfileSection.EMERGENCY_CONTACTS] = [made]
            built.labels.append("Emergency contact")

    if values.get("mother_name"):
        made = attempt(
            "Mother's name",
            lambda: FamilyMember(name=values["mother_name"], relationship=Relationship.MOTHER),
        )
        if made is not None:
            built.sections[ProfileSection.FAMILY_MEMBERS] = [made]
            built.labels.append("Family (mother)")

    level_label = values.get("education.level")
    qualification = values.get("education.qualification") or level_label
    if qualification:
        made = attempt(
            "Education",
            lambda: Education(
                level=EducationLevel(
                    choice["education.level"].value_of(level_label) if level_label else "other"
                ),
                qualification=qualification,
                specialisation=values.get("education.specialisation"),
                institution=values.get("education.institution"),
                year=values.get("education.year"),
                is_highest=True,
            ),
        )
        if made is not None:
            built.sections[ProfileSection.EDUCATION] = [made]
            built.labels.append("Education")

    if values.get("previous_employment.employer"):
        start = values.get("previous_employment.from_date")
        end = values.get("previous_employment.to_date")
        if not (start and end):
            skipped.append("Previous employment (the from and to dates are needed)")
        else:
            made = attempt(
                "Previous employment",
                lambda: PreviousEmployment(
                    employer=values["previous_employment.employer"],
                    designation=values.get("previous_employment.designation"),
                    from_date=start,
                    to_date=end,
                    location=values.get("previous_employment.location"),
                    reason_for_leaving=(values.get("previous_employment.reason_for_leaving") or "")[
                        :500
                    ]
                    or None,
                ),
            )
            if made is not None:
                built.sections[ProfileSection.PREVIOUS_EMPLOYMENT] = [made]
                built.labels.append("Previous employment")

    statutory = {
        key: values[key]
        for key in ("pan", "aadhaar", "uan", "esi_number", "pf_number")
        if values.get(key)
    }
    if statutory:
        built.statutory = attempt("PAN/UAN/ESI", lambda: StatutoryDetails(**statutory))

    if values.get("bank.account_number") or values.get("bank.ifsc"):
        built.bank = attempt(
            "Salary bank account",
            lambda: BankAccountDetails(
                account_number=values.get("bank.account_number") or "",
                ifsc=values.get("bank.ifsc") or "",
                account_holder_name=values.get("bank.account_holder_name") or holder or "—",
                bank_name=values.get("bank.bank_name"),
            ),
        )
    return built, skipped


async def apply_to_joiner(
    session: AsyncSession,
    user: User,
    request_id: uuid.UUID,
    employee: Employee,
    *,
    hiring_snapshot: dict[str, Any],
    request: Request | None = None,
) -> list[str]:
    """Copy a sent-back form onto a joiner just created. No commit.

    Returns what was copied, in words, for the done screen.
    """
    permissions.require_hr(user, detail="Only HR adds new joiners.")
    row = await _request_row(session, user, request_id)
    state = _state(row)
    if state != "submitted":
        raise _conflict(
            "That joining form was already used to add someone."
            if state == "added"
            else "That joining form cannot be used: it has not been sent back, or was withdrawn."
        )
    values = _by_target(row)
    built, skipped = _profile_sections(values, employee.full_name)

    profile = EmployeeProfile(
        tenant_id=user.tenant_id,
        employee_id=employee.id,
        personal={},
        addresses={},
        emergency_contacts=[],
        family_members=[],
        nominees=[],
        education=[],
        previous_employment=[],
        hiring_snapshot={
            **hiring_snapshot,
            "joining_form": row.form_name,
            "joining_form_sent_back_at": row.submitted_at.isoformat() if row.submitted_at else None,
        },
    )
    for section, data in built.sections.items():
        stored = (
            [item.model_dump(mode="json") for item in data]
            if isinstance(data, list)
            else data.model_dump(mode="json")
        )
        setattr(profile, section.value, stored)
    session.add(profile)
    await session.flush()
    copied = list(built.labels)

    if built.statutory is not None:
        await profiles.apply_section(
            session,
            user,
            employee,
            StatutoryWrite(section="statutory", data=built.statutory),
            request=request,
        )
        copied.append("PAN/Aadhaar/UAN/ESI")
    if built.bank is not None:
        await profiles.apply_section(
            session,
            user,
            employee,
            BankAccountWrite(section="bank_account", data=built.bank),
            request=request,
        )
        copied.append("Salary bank account")

    moved = 0
    labels = {spec["key"]: spec for spec in row.fields or []}
    for key, items in _file_entries(row).items():
        spec = labels.get(key, {})
        target = str(spec.get("saves_to") or "document.other")
        category = target.split(".", 1)[1] if target.startswith("document.") else "other"
        for item in items:
            session.add(
                EmployeeDocument(
                    tenant_id=user.tenant_id,
                    employee_id=employee.id,
                    category=category,
                    title=str(spec.get("label") or "Joining document")[:255],
                    file_url=item["storage_key"],
                    file_size_bytes=int(item.get("size") or 0) or None,
                    mime_type=item.get("mime_type"),
                    remark=f"From the joining form: {item.get('file_name') or 'document'}"[:500],
                    is_employee_visible=True,
                    uploaded_by_user_id=user.id,
                    # The joiner uploaded it: a claim until HR has looked.
                    verification_status="pending",
                )
            )
            moved += 1
    if moved:
        copied.append(f"{moved} document{'s' if moved != 1 else ''} to their vault")
    row.files = {}
    row.status = JoiningFormStatus.ADDED.value
    row.employee_id = employee.id
    row.added_at = _now()
    await session.flush()
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="joining_form_request",
        entity_id=row.id,
        actor=user,
        changes={"employee_code": employee.employee_code, "copied": copied, "skipped": skipped},
        summary=f"Filled {employee.employee_code}'s record from their joining form",
        request=request,
    )
    return copied + [f"Not copied: {note}" for note in skipped]


# ═══════════════════════════════════════════════════════════════════════════
# Emails
# ═══════════════════════════════════════════════════════════════════════════


async def _send_email(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    event_key: str,
    payload: dict[str, Any],
    recipients: list[tuple[str, str]],
    audience: email_brand.Audience,
    actions: tuple[EmailAction, ...] = (),
) -> int:
    """Never raises: a form stands whether or not the email goes."""
    from app.services.notifications.adapters import OutboundMessage
    from app.services.notifications.dispatch import email_adapter_for, email_wording, render

    if not recipients:
        return 0
    try:
        wording = await email_wording(session, tenant_id, event_key)
        if wording is None:
            return 0
        subject, body = render(wording[0], payload), render(wording[1], payload)
        rendered = await email_brand.compose(
            session, tenant_id, subject=subject, body=body, audience=audience, actions=actions
        )
        adapter, relay = await email_adapter_for(session, tenant_id)
    except Exception:
        logger.warning("Joining form email %s could not be built", event_key, exc_info=True)
        return 0
    if relay == "console":
        # No mail relay: the development fallback only logs. Saying "emailed"
        # would leave HR waiting for a reply to an email nobody received.
        logger.info("Joining form email %s not sent: no mail relay is set up", event_key)
        return 0
    sent = 0
    for name, address in recipients:
        try:
            await adapter.send(
                OutboundMessage(
                    recipient_name=name,
                    recipient_email=address,
                    recipient_phone=None,
                    subject=subject,
                    event_key=event_key,
                    **email_brand.as_message_fields(rendered),
                )
            )
            sent += 1
        except Exception:
            logger.warning(
                "Joining form email %s to one recipient failed", event_key, exc_info=True
            )
    return sent


async def email_invite(session: AsyncSession, row: JoiningFormRequest, token: str) -> bool:
    url = link_for(token)
    if url is None:
        return False
    tenant = await session.get(Tenant, row.tenant_id)
    name = row.candidate_name or row.candidate_email.split("@")[0]
    sent = await _send_email(
        session,
        row.tenant_id,
        event_key=INVITE_EVENT,
        payload={
            "candidate_name": name,
            "company_name": tenant.name if tenant else "",
            "form_name": row.form_name,
            "expires_on": row.expires_at.astimezone(UTC).strftime("%d %b %Y"),
        },
        recipients=[(name, row.candidate_email)],
        audience="joiner",
        actions=(EmailAction(label="Fill in your joining form", url=url),),
    )
    return sent > 0


def _answers_text(row: JoiningFormRequest) -> str:
    answers = _answers(row)
    files = _file_entries(row)
    blocks: list[str] = []
    section = None
    for spec in row.fields or []:
        if spec.get("type") == "file":
            names = [item.get("file_name") or "document" for item in files.get(spec["key"], [])]
            shown = f"{len(names)} attached ({', '.join(names)})" if names else None
        else:
            shown = _shown(spec, answers.get(spec["key"]))
        if shown is None:
            continue
        if spec.get("section") != section:
            section = spec.get("section")
            blocks.append(f"\n**{section}**")
        label = spec["label"] if spec.get("type") != "consent" else "Declaration"
        blocks.append(f"- {label}: {shown}")
    return "\n".join(blocks).strip()


async def email_submitted(session: AsyncSession, row: JoiningFormRequest) -> int:
    """The answers to the people copied, and to the HR person who sent the form."""
    recipients: list[tuple[str, str]] = [(address, address) for address in row.cc_emails or []]
    if row.sent_by_user_id:
        sender = await session.get(User, row.sent_by_user_id)
        copied = {address for _, address in recipients}
        if (
            sender is not None
            and sender.is_active
            and sender.email
            and sender.email.lower() not in copied
        ):
            recipients.append((sender.full_name or sender.email, sender.email.lower()))
    submitted = row.submitted_at or _now()
    name = row.candidate_name or row.candidate_email
    return await _send_email(
        session,
        row.tenant_id,
        event_key=SUBMITTED_EVENT,
        # `answers` last: it is the person's own text, so nothing in it may be
        # taken for one of the other placeholders.
        payload={
            "candidate_name": name,
            "candidate_email": row.candidate_email,
            "form_name": row.form_name,
            "submitted_on": submitted.astimezone(UTC).strftime("%d %b %Y"),
            "answers": _answers_text(row),
        },
        recipients=recipients,
        audience="joining_copy",
    )


# ═══════════════════════════════════════════════════════════════════════════
# The link: no sign-in
# ═══════════════════════════════════════════════════════════════════════════


async def _resolve(session: AsyncSession, token: str) -> tuple[Tenant, JoiningFormRequest]:
    if not token or len(token) > 200:
        raise _gone("This link is not valid. Check you opened the whole link from the email.")
    # The token names one form in one workspace; its hash is unique across them.
    row = await session.scalar(
        select(JoiningFormRequest).where(JoiningFormRequest.token_hash == _hash(token))
    )
    if row is None:
        raise _gone(
            "This link is not valid, or a newer one was sent. Open the latest email from HR."
        )
    tenant = await session.get(Tenant, row.tenant_id)
    if tenant is None or not tenant.is_active:
        raise _gone("This workspace is not active.")
    return tenant, row


def _public_state(row: JoiningFormRequest) -> str:
    state = _state(row)
    return "open" if state == "sent" else state


async def public_form(session: AsyncSession, token: str, request: Request) -> dict[str, Any]:
    """The form the link shows. Changes nothing; never shows earlier answers."""
    from app.services.identity import directory

    throttle(request, READ_LIMIT)
    tenant, row = await _resolve(session, token)
    return {
        "state": _public_state(row),
        "company_name": tenant.name,
        "logo_url": directory.logo_url(tenant),
        "form_name": row.form_name,
        "intro": row.intro,
        "candidate_name": row.candidate_name,
        "candidate_email": row.candidate_email,
        "expires_at": row.expires_at,
        "submitted_at": row.submitted_at,
        "fields": list(row.fields or []),
        "max_file_bytes": await uploads.limit_bytes(session, tenant.id),
        "max_files_per_field": catalogue.MAX_FILES_PER_FIELD,
    }


def _file_name(name: str | None) -> str:
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    clean = "".join(ch for ch in base if ch.isprintable() and ch not in '<>"').strip()
    return clean[:200] or "document"


async def submit(
    session: AsyncSession,
    token: str,
    request: Request,
    *,
    answers_json: str | None,
    uploads_by_field: list[tuple[str, UploadFile]],
) -> tuple[JoiningFormRequest, list[str]]:
    """Take the answers. Returns the row and the files stored, so a caller that
    fails to commit can remove them. Caller commits, then `email_submitted`."""
    throttle(request, SUBMIT_LIMIT)
    tenant, row = await _resolve(session, token)
    state = _public_state(row)
    if state == "submitted" or state == "added":
        raise _conflict("You have already sent this form. Contact HR if anything needs changing.")
    if state == "expired":
        raise _gone("This link has expired. Ask HR to send the form again.")
    if state == "cancelled":
        raise _gone("HR withdrew this form. Contact them if you think that is a mistake.")

    try:
        raw = json.loads(answers_json or "{}")
    except ValueError as exc:
        raise _unprocessable(
            "The answers could not be read. Reload the page and try again."
        ) from exc
    if not isinstance(raw, dict):
        raise _unprocessable("The answers could not be read. Reload the page and try again.")

    fields = list(row.fields or [])
    file_fields = {spec["key"] for spec in fields if spec.get("type") == "file"}
    counts: dict[str, int] = {}
    for key, _upload in uploads_by_field:
        if key not in file_fields:
            raise _unprocessable("A file was attached to a question that does not take one.")
        counts[key] = counts.get(key, 0) + 1
    if len(uploads_by_field) > MAX_FILES_PER_FORM:
        raise _unprocessable(f"Attach at most {MAX_FILES_PER_FORM} files in all.")

    clean, problems = catalogue.check_answers(fields, raw, counts, india_today())
    if problems:
        raise _unprocessable(
            {
                "message": "Some answers need a fix before the form can go.",
                "fields": problems.fields,
            }
        )

    storage = get_storage()
    stored: dict[str, list[dict[str, Any]]] = {}
    keys: list[str] = []
    try:
        for key, upload in uploads_by_field:
            data = await uploads.read_file(upload, session, tenant.id)
            try:
                accepted = await uploads.accept(
                    data, max_bytes=await uploads.limit_bytes(session, tenant.id)
                )
            except FileRejectedError as exc:
                raise _unprocessable(
                    {
                        "message": "A file could not be accepted.",
                        "fields": {key: f"{_file_name(upload.filename)}: {exc}"},
                    }
                ) from exc
            storage_key = storage.new_key(tenant.id, _NAMESPACE, accepted.kind.extension)
            await storage.put(storage_key, accepted.data)
            keys.append(storage_key)
            stored.setdefault(key, []).append(
                {
                    "storage_key": storage_key,
                    "file_name": _file_name(upload.filename),
                    "size": len(accepted.data),
                    "mime_type": accepted.kind.mime_type,
                }
            )
    except StorageError as exc:
        await remove_files(keys)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Your documents could not be saved just now. Please try again in a minute.",
        ) from exc
    except HTTPException:
        await remove_files(keys)
        raise

    row.answers = json.dumps(clean)
    row.files = stored
    row.status = JoiningFormStatus.SUBMITTED.value
    row.submitted_at = _now()
    await session.flush()
    await audit.record(
        session,
        tenant_id=row.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="joining_form_request",
        entity_id=row.id,
        actor_type="candidate",
        changes={"answers": len(clean), "files": len(keys)},
        summary=f"{row.candidate_email} sent their joining form",
    )
    return row, keys
