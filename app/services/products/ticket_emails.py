"""Writing to each other by email from a helpdesk ticket.

Onboarding raises one CGB Helpdesk ticket per IT task. The person who gave the
task and the person doing it talk about it on the ticket's page, and every
message is an email: to the other side, the sender on copy, with files, anyone
else copied, and the earlier messages below it. One ticket is one thread in the
inbox. The message goes on the ticket's own conversation too, for IT.

**The message stands whether or not the email goes.** It is saved first; the
email and the ticket follow the commit. An email that fails keeps its reason and
can be sent again. A message finishes the task only when its sender says so.

**Who may see it** is the helpdesk's to say: every call reads the ticket there
as the caller first. **Who may write**: the people in the conversation, or HR.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions
from app.core.deps import tenant_scoped
from app.models.audit import AuditAction
from app.models.employee import Employee
from app.models.onboarding import (
    OnboardingOwnerType,
    OnboardingPlan,
    OnboardingTask,
    OnboardingTaskStatus,
)
from app.models.product_link import ProductLink
from app.models.ticket_email import TicketEmail
from app.models.user import User
from app.services import audit, uploads
from app.services.helpdesk.service import safe_file_name
from app.services.notifications import dispatch, email_brand
from app.services.notifications.adapters import (
    Attachment,
    OutboundMessage,
    PermanentFailure,
    TransientFailure,
)
from app.services.notifications.email_layout import EmailAction
from app.services.onboarding import helpdesk_tasks
from app.services.onboarding import service as onboarding
from app.services.products import data as products_data
from app.services.products import helpdesk
from app.services.storage import StorageError, get_storage

__all__ = [
    "MAX_CC",
    "MAX_FILES",
    "MAX_TOTAL_BYTES",
    "download",
    "read",
    "send",
    "send_again",
]

logger = logging.getLogger("askmira.products.ticket_emails")

EVENT = "helpdesk.ticket_email"
MAX_FILES = 5
MAX_CC = 10
#: Together, what the email can carry: mail servers commonly refuse 25 MB, and
#: attachments grow by a third on the way.
MAX_TOTAL_BYTES = 15 * 1024 * 1024
NO_RELAY = "No mail server is set up, so the email was not sent."
#: How much of the earlier conversation an email repeats.
HISTORY_MESSAGES = 10
HISTORY_CHARS = 1000
_INDIA = ZoneInfo("Asia/Kolkata")


@dataclass(slots=True)
class _Context:
    """One ticket, the onboarding task it was raised for, and the emails about it."""

    ticket: dict[str, Any]
    ticket_id: uuid.UUID
    #: The conversation as the helpdesk has it.
    messages: list[dict[str, Any]] = field(default_factory=list)
    task: OnboardingTask | None = None
    plan: OnboardingPlan | None = None
    #: Oldest first.
    rows: list[TicketEmail] = field(default_factory=list)


def _refuse(code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


async def _context(session: AsyncSession, user: User, ticket_id: str) -> _Context:
    """The ticket as the helpdesk shows it to the caller (refused there, refused here)."""
    page = await helpdesk.ticket(session, user, ticket_id)
    found = _Context(
        ticket=page["ticket"], ticket_id=uuid.UUID(ticket_id), messages=page["messages"]
    )
    ref = str(found.ticket.get("ref") or "")[:12]
    if not ref:
        return found
    # The task carries its ticket's number in the note sending left on it.
    candidates = await session.scalars(
        tenant_scoped(
            select(OnboardingTask).where(
                OnboardingTask.owner_type == OnboardingOwnerType.IT,
                OnboardingTask.description.contains(f"ticket #{ref}.", autoescape=True),
            ),
            OnboardingTask,
            user,
        )
    )
    tasks = [t for t in candidates.all() if helpdesk_tasks.state_of(t.description)["ref"] == ref]
    if len(tasks) != 1:
        return found
    found.task = tasks[0]
    found.plan = await session.scalar(
        tenant_scoped(
            select(OnboardingPlan).where(OnboardingPlan.id == found.task.plan_id),
            OnboardingPlan,
            user,
        )
    )
    rows = await session.scalars(
        tenant_scoped(
            select(TicketEmail)
            .where(TicketEmail.task_id == found.task.id)
            .order_by(TicketEmail.created_at, TicketEmail.id),
            TicketEmail,
            user,
        )
    )
    found.rows = list(rows.all())
    return found


async def _it_team(session: AsyncSession, user: User) -> set[str]:
    """The login emails of the helpdesk's IT team, from its last people sync."""
    link = await session.scalar(
        tenant_scoped(select(ProductLink), ProductLink, user).where(
            ProductLink.product == helpdesk.PRODUCT
        )
    )
    return {str(email).lower() for email in (link.member_roles or {})} if link else set()


async def _holder(session: AsyncSession, user: User, ticket: dict[str, Any]) -> User | None:
    """The IT team member the ticket is assigned to, when exactly one login fits.

    The helpdesk gives a name, not an address, so the name only counts for
    someone the helpdesk itself lists on its IT team.
    """
    name = " ".join(str(ticket.get("assignee") or "").split()).lower()
    team = await _it_team(session, user) if name else set()
    if not team:
        return None
    people = await session.scalars(
        tenant_scoped(select(User).where(User.is_active.is_(True)), User, user)
    )
    fits = [
        p
        for p in people.all()
        if (p.email or "").lower() in team and " ".join((p.full_name or "").split()).lower() == name
    ]
    return fits[0] if len(fits) == 1 else None


async def _assigner(session: AsyncSession, user: User, plan: OnboardingPlan) -> User | None:
    """Who gave the task: whoever started the onboarding, else the first HR login."""
    if plan.started_by_user_id:
        starter = await session.scalar(
            tenant_scoped(select(User).where(User.id == plan.started_by_user_id), User, user)
        )
        if starter is not None and starter.is_active and starter.email:
            return starter
    return await session.scalar(
        tenant_scoped(
            select(User)
            .where(User.is_active.is_(True), User.role.in_(permissions.HR_ROLES))
            .order_by(User.created_at)
            .limit(1),
            User,
            user,
        )
    )


@dataclass(slots=True)
class _People:
    """Both sides of the conversation, as far as AskMiraa knows them."""

    assigner: User | None = None
    #: The IT team member the ticket is assigned to.
    holder: User | None = None
    #: Name and address of whoever does the task.
    doer: tuple[str, str] | None = None


def _named(person: User) -> tuple[str, str]:
    return person.full_name or person.email, person.email.lower()


async def _people(session: AsyncSession, user: User, found: _Context) -> _People:
    if found.task is None or found.plan is None:
        return _People()
    people = _People(
        assigner=await _assigner(session, user, found.plan),
        holder=await _holder(session, user, found.ticket),
    )
    assigner = people.assigner
    assignee = None
    if found.task.assignee_user_id:
        assignee = await session.scalar(
            tenant_scoped(select(User).where(User.id == found.task.assignee_user_id), User, user)
        )
    for person in (assignee, people.holder):
        if person is None or not person.is_active or not person.email:
            continue
        if assigner is None or person.id != assigner.id:
            people.doer = _named(person)
            return people
    # Nobody on record: whoever the assigner wrote to last.
    for row in reversed(found.rows):
        if assigner is not None and row.to_email != assigner.email.lower():
            people.doer = (row.to_name, row.to_email)
            break
    return people


def _other_side(user: User, people: _People) -> tuple[str, str] | None:
    """Who a message from the caller goes to: the doer from the assigner, else the assigner."""
    if people.assigner is None:
        return None
    return people.doer if people.assigner.id == user.id else _named(people.assigner)


def _is_joiner(user: User, found: _Context) -> bool:
    return (
        found.plan is not None
        and user.employee_id is not None
        and user.employee_id == found.plan.employee_id
    )


def _may_send(user: User, found: _Context, people: _People) -> bool:
    if found.task is None or found.ticket.get("can_reply") is False:
        return False
    if people.assigner is not None and people.assigner.id == user.id:
        return True
    if _is_joiner(user, found):
        return False
    mine = (user.email or "").lower()
    return (
        permissions.is_hr(user)
        or found.task.assignee_user_id == user.id
        or (people.holder is not None and people.holder.id == user.id)
        or any(mine == row.to_email or mine in row.cc_emails for row in found.rows)
    )


def _may_finish(user: User, found: _Context, people: _People) -> bool:
    if found.task is None or found.plan is None:
        return False
    if onboarding.can_complete(user, found.plan, found.task):
        return True
    # The ticket's holder does the task as its assignee would: same rules on
    # the plan, the task's state and the joiner.
    return (
        people.holder is not None
        and people.holder.id == user.id
        and not _is_joiner(user, found)
        and onboarding.is_open(found.plan, found.task)
    )


def _may_resend(user: User, row: TicketEmail) -> bool:
    return row.emailed_at is None and (row.sent_by_user_id == user.id or permissions.is_hr(user))


async def _names(session: AsyncSession, user: User, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = await session.execute(
        tenant_scoped(select(User.id, User.full_name).where(User.id.in_(ids)), User, user)
    )
    return {person: name for person, name in rows.all()}


async def _suggested(session: AsyncSession, user: User, ticket: dict[str, Any]) -> str | None:
    """The one login whose name begins as the ticket's assignee is named there.

    Only offered in the form for the sender to check, never written to unasked.
    """
    name = " ".join(str(ticket.get("assignee") or "").split()).lower()
    if len(name) < 3:
        return None
    people = await session.execute(
        tenant_scoped(
            select(User.full_name, User.email).where(
                User.is_active.is_(True), User.full_name.istartswith(name, autoescape=True)
            ),
            User,
            user,
        )
    )
    fits = [email for full, email in people.all() if f"{full.lower()} ".startswith(f"{name} ")]
    return fits[0] if len(fits) == 1 else None


async def _view(
    session: AsyncSession, user: User, found: _Context, people: _People
) -> dict[str, Any]:
    task = found.task
    ids = {row.sent_by_user_id for row in found.rows if row.sent_by_user_id}
    if task is not None and task.completed_by_user_id:
        ids.add(task.completed_by_user_id)
    names = await _names(session, user, ids)
    can_send = _may_send(user, found, people)
    to = _other_side(user, people) if can_send else None
    return {
        "task": task.title if task else None,
        "done": {"at": task.completed_at, "by": names.get(task.completed_by_user_id)}
        if task is not None and task.status is OnboardingTaskStatus.DONE and task.completed_at
        else None,
        "can_finish": _may_finish(user, found, people),
        "can_send": can_send,
        "to": to[0] if to else None,
        "to_suggestion": await _suggested(session, user, found.ticket)
        if can_send and to is None
        else None,
        "emails": [
            {
                "id": row.id,
                "at": row.created_at,
                "by": names.get(row.sent_by_user_id),
                "message": row.message,
                "files": [{"name": f["name"], "size": f["size"]} for f in row.files],
                "to": row.to_name,
                "cc": row.cc_emails,
                "emailed": row.emailed_at is not None,
                "email_error": row.email_error,
                "can_resend": _may_resend(user, row),
                "helpdesk_message_id": row.helpdesk_message_id,
            }
            for row in found.rows
        ],
    }


async def read(session: AsyncSession, user: User, ticket_id: str) -> dict[str, Any]:
    """The emails sent from this ticket, and what the caller may do about its task."""
    found = await _context(session, user, ticket_id)
    return await _view(session, user, found, await _people(session, user, found))


def _copies(to: str, *addresses: str | None) -> list[str]:
    out: list[str] = []
    for address in addresses:
        clean = (address or "").strip().lower()
        if clean and clean != to.lower() and clean not in out:
            out.append(clean)
    return out


async def _chosen(session: AsyncSession, user: User, address: str) -> tuple[str, str]:
    """An address the sender typed, with its person's name when it is a login here."""
    clean = address.strip().lower()
    person = await session.scalar(
        tenant_scoped(
            select(User).where(func.lower(User.email) == clean, User.is_active.is_(True)),
            User,
            user,
        )
    )
    return _named(person) if person is not None else (clean, clean)


async def send(
    session: AsyncSession,
    user: User,
    ticket_id: str,
    *,
    message: str,
    to: str | None = None,
    cc: list[str],
    files: list[tuple[str | None, bytes]],
    finish: bool = False,
    request: Request | None = None,
) -> dict[str, Any]:
    """Save a message, email it to the other side, and put it on the ticket.

    `finish`: the message says the work is done, so the task is marked done with it.
    """
    message = message.strip()
    if not message:
        raise _refuse(422, "Write a message first.")
    if len(files) > MAX_FILES:
        raise _refuse(422, f"Attach at most {MAX_FILES} files.")
    if len(cc) > MAX_CC:
        raise _refuse(422, f"Copy at most {MAX_CC} people.")

    found = await _context(session, user, ticket_id)
    if found.task is None:
        raise _refuse(409, "This ticket was not raised for an onboarding task.")
    if found.ticket.get("can_reply") is False:
        raise _refuse(409, "This ticket is closed.")
    people = await _people(session, user, found)
    if not _may_send(user, found, people):
        raise permissions.forbidden("Only the people working on this task, or HR, can write here.")
    if finish and not _may_finish(user, found, people):
        if found.plan is None or not onboarding.is_open(found.plan, found.task):
            raise _refuse(409, f"'{found.task.title}' is no longer open.")
        raise permissions.forbidden("Only the person doing this task, or HR, can mark it done.")
    recipient = _other_side(user, people)
    if recipient is None:
        if not to:
            raise _refuse(422, "Say who to send this to.")
        recipient = await _chosen(session, user, to)

    accepted = [
        (name, await uploads.accept_for_tenant(session, user.tenant_id, data))
        for name, data in files
    ]
    if sum(item.size for _, item in accepted) > MAX_TOTAL_BYTES:
        raise _refuse(413, "The files are over 15 MB together, too large to email. Attach fewer.")

    storage = get_storage()
    stored: list[dict[str, Any]] = []
    try:
        for name, item in accepted:
            key = storage.new_key(user.tenant_id, "helpdesk", item.kind.extension)
            await storage.put(key, item.data)
            stored.append(
                {
                    "key": key,
                    "name": safe_file_name(name, item.kind.extension),
                    "size": item.size,
                    "mime_type": item.kind.mime_type,
                }
            )
        row = TicketEmail(
            tenant_id=user.tenant_id,
            task_id=found.task.id,
            ticket_id=found.ticket_id,
            sent_by_user_id=user.id,
            message=message,
            files=stored,
            to_name=recipient[0],
            to_email=recipient[1],
            cc_emails=_copies(recipient[1], user.email, *cc),
        )
        session.add(row)
        await session.flush()
        if finish and found.plan is not None:
            await onboarding.mark_done(
                session, user, found.plan, found.task, note=message, request=request
            )
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            action=AuditAction.CREATE,
            entity_type="ticket_email",
            entity_id=row.id,
            actor=user,
            changes={
                "ticket": str(found.ticket.get("ref") or "")[:12],
                "files": len(stored),
                "copied": len(row.cc_emails),
            },
            summary=f"Wrote about '{found.task.title}' from its {helpdesk.BRAND} ticket",
            request=request,
        )
        await session.commit()
    except BaseException as exc:
        await session.rollback()
        # Nothing was saved, so no file may linger that no row points at.
        for item in stored:
            with contextlib.suppress(StorageError):
                await storage.delete(item["key"])
        if isinstance(exc, StorageError):
            raise _refuse(503, str(exc)) from exc
        raise

    await _email(session, user, found, row, [item.data for _, item in accepted])
    await _post(session, user, found, row)
    await session.commit()
    found.rows.append(row)
    return await _view(session, user, found, people)


def _when(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _history(found: _Context, names: dict[uuid.UUID, str], row: TicketEmail) -> list[str]:
    """The conversation before this message, newest first, as lines for the email."""
    on_ticket = {r.helpdesk_message_id for r in found.rows if r.helpdesk_message_id}
    earlier = [
        (r.created_at, names.get(r.sent_by_user_id) or "Someone", r.message)
        for r in found.rows
        if r.id != row.id
    ] + [
        (at, str(m.get("from") or "Someone"), str(m.get("text") or ""))
        for m in found.messages
        if m.get("id") not in on_ticket and (at := _when(m.get("at"))) is not None
    ]
    earlier = sorted((e for e in earlier if e[0] < row.created_at), key=lambda e: e[0])
    lines: list[str] = []
    for at, name, said in reversed(earlier[-HISTORY_MESSAGES:]):
        local = at.astimezone(_INDIA)
        text = said if len(said) <= HISTORY_CHARS else said[:HISTORY_CHARS].rstrip() + "…"
        lines += ["", f"{name}, {local:%d %b %Y, %I:%M %p}:", text]
    return ["", "──── Earlier messages ────", *lines] if lines else []


async def _email(
    session: AsyncSession, user: User, found: _Context, row: TicketEmail, contents: list[bytes]
) -> None:
    """Send one message and record how it went. Never raises: it is already saved."""
    task, plan = found.task, found.plan
    assert task is not None and plan is not None
    try:
        employee = await session.get(Employee, plan.employee_id)
        ids = {r.sent_by_user_id for r in [*found.rows, row] if r.sent_by_user_id}
        names = await _names(session, user, ids)
        whom = f"{employee.full_name} ({employee.employee_code})" if employee else "a new joiner"
        # The same on every message, or a mail client starts a new thread.
        subject = f"{task.title}: {whom}"
        lines = [f"{names.get(row.sent_by_user_id) or 'Someone'} wrote:", "", row.message]
        if row.files:
            lines += ["", "Attached: " + ", ".join(f["name"] for f in row.files)]
        if task.status is OnboardingTaskStatus.DONE:
            lines += ["", f"The task '{task.title}' is done."]
        lines += _history(found, names, row)
        portal = email_brand.portal_url().rstrip("/")
        page = f"{portal}/linked/{helpdesk.PRODUCT}/tickets/{found.ticket_id}"
        rendered = await email_brand.compose(
            session,
            row.tenant_id,
            subject=subject,
            body="\n".join(lines),
            audience="ticket",
            with_button=False,
            actions=(EmailAction("Reply in AskMiraa", page),) if portal else (),
        )
        adapter, relay = await dispatch.email_adapter_for(session, row.tenant_id)
        if relay == "console":
            # The development fallback only logs: never call that "sent".
            row.email_error = NO_RELAY
            return
        await adapter.send(
            OutboundMessage(
                recipient_name=row.to_name,
                recipient_email=row.to_email,
                recipient_phone=None,
                subject=subject,
                event_key=EVENT,
                cc=tuple(row.cc_emails),
                thread=f"ticket{found.ticket_id.hex}",
                attachments=tuple(
                    Attachment(filename=f["name"], data=data, mime_type=f["mime_type"])
                    for f, data in zip(row.files, contents, strict=True)
                ),
                **email_brand.as_message_fields(rendered),
            )
        )
        row.emailed_at, row.email_error = datetime.now(UTC), None
    except (PermanentFailure, TransientFailure) as exc:
        row.email_error = str(exc)[:1000]
    except Exception:
        logger.exception("An email about ticket %s failed", found.ticket_id)
        row.email_error = "The email could not be sent."


async def _post(session: AsyncSession, user: User, found: _Context, row: TicketEmail) -> None:
    """Put it on the ticket too, for IT. A helpdesk that refuses changes nothing here."""
    text = row.message
    if row.files:
        text += "\n\nFiles, in AskMiraa: " + ", ".join(f["name"] for f in row.files)
    try:
        answer = await products_data.act(
            session,
            user,
            helpdesk.PRODUCT,
            "reply",
            {"ticket_id": str(found.ticket_id), "message": text[:4000]},
        )
    except products_data.ProductUnavailableError as exc:
        logger.warning("Ticket %s did not take a message: %s", found.ticket_id, exc)
        return
    written = answer.get("message")
    if isinstance(written, dict) and written.get("id"):
        row.helpdesk_message_id = str(written["id"])[:64]


async def _file(item: dict[str, Any]) -> bytes:
    try:
        data = await get_storage().get(item["key"])
    except StorageError as exc:
        raise _refuse(503, str(exc)) from exc
    if data is None:
        raise _refuse(404, f"The stored file '{item['name']}' is missing.")
    return data


def _row(found: _Context, email_id: uuid.UUID) -> TicketEmail:
    row = next((r for r in found.rows if r.id == email_id), None)
    if row is None:
        raise _refuse(404, "There is no such message on this ticket.")
    return row


async def send_again(
    session: AsyncSession,
    user: User,
    ticket_id: str,
    email_id: uuid.UUID,
    *,
    request: Request | None = None,
) -> dict[str, Any]:
    """Send an email that did not go."""
    found = await _context(session, user, ticket_id)
    row = _row(found, email_id)
    # Locked: two clicks together must send one email.
    await session.refresh(row, with_for_update=True)
    if row.emailed_at is not None:
        raise _refuse(409, "The email has already been sent.")
    if not _may_resend(user, row):
        raise permissions.forbidden("Only the person who wrote this, or HR, can send it again.")
    await _email(session, user, found, row, [await _file(item) for item in row.files])
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="ticket_email",
        entity_id=row.id,
        actor=user,
        changes={"emailed": row.emailed_at is not None},
        summary="Sent an email about a helpdesk ticket again",
        request=request,
    )
    await session.commit()
    return await _view(session, user, found, await _people(session, user, found))


async def download(
    session: AsyncSession,
    user: User,
    ticket_id: str,
    email_id: uuid.UUID,
    index: int,
    *,
    request: Request | None = None,
) -> tuple[str, str, bytes]:
    """One attached file, for anyone the helpdesk shows the ticket to."""
    row = _row(await _context(session, user, ticket_id), email_id)
    if not 0 <= index < len(row.files):
        raise _refuse(status.HTTP_404_NOT_FOUND, "There is no such file.")
    item = row.files[index]
    data = await _file(item)
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.EXPORT,
        entity_type="ticket_email",
        entity_id=row.id,
        actor=user,
        summary="Downloaded a file sent about a helpdesk ticket",
        request=request,
    )
    await session.commit()
    return item["name"], item["mime_type"], data
