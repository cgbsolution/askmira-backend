"""A leaver's IT clearance items, sent to CGB Helpdesk when it is linked.

The exit checklist gives IT its own items: collect the laptop and the other
company assets, deactivate the work Gmail. With the helpdesk linked, that is
where the IT team works, so starting an exit raises **one helpdesk ticket per IT
item**, as the person who started it, after the exit is saved. The asset item
lists what to collect (HR ticks or adds the items when starting the exit), so
IT knows what to ask back for.

An IT item is one in the IT department that is not an automatic "return this
asset" line (those follow the asset register, see `app.services.assets.exit_hooks`).

What the ticket says is kept on the item itself, after its title, the same way
onboarding keeps it on a joiner's IT task: "In CGB Helpdesk as ticket #123." or
"Not sent to CGB Helpdesk (why). Raise it there by hand." `title_of` gives the
title alone, for everywhere the item is named.

Starting an exit never waits on the helpdesk: if it cannot be reached or
refuses, the exit still opens, the item says so, and HR can send it again.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

from fastapi import Request
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import has_direct_reports, tenant_scoped
from app.models.audit import AuditAction
from app.models.employee import Employee
from app.models.exit_workflow import ClearanceItem, ClearanceStatus, ExitRecord, ExitStatus
from app.models.tenant import Tenant
from app.models.user import User
from app.services import audit
from app.services.onboarding.helpdesk_tasks import (
    BRAND,
    ITEMS_LABEL,
    PRODUCT,
    categories_of,
    drop_failures,
    state_of,
)
from app.services.products import data as products

__all__ = [
    "DESCRIPTION_LIMIT",
    "NOTE_ROOM",
    "drain",
    "is_it_item",
    "items_of",
    "send_after_commit",
    "send_again",
    "send_it_items",
    "send_item_to_helpdesk",
    "ticket_state",
    "title_of",
]

logger = logging.getLogger("askmira.exits.helpdesk")

#: `ClearanceItem.description` is a String(512).
DESCRIPTION_LIMIT = 512
#: Room kept after the title and items for the note sending leaves.
NOTE_ROOM = 120

_IT_DEPARTMENT = re.compile(r"^\s*(it|information technology)\b", re.IGNORECASE)

#: What an IT item is about, by words in its title, and the categories it goes in, best first.
_ASSET_WORDS = (
    "laptop",
    "desktop",
    "computer",
    "hardware",
    "device",
    "monitor",
    "phone",
    "equipment",
    "asset",
    "charger",
    "id card",
)
_ACCESS_WORDS = (
    "email",
    "e-mail",
    "mail",
    "account",
    "login",
    "access",
    "vpn",
    "software",
    "licen",
)
_TOPICS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (_ASSET_WORDS, ("hardware", "asset", "equipment", "device")),
    # Taking an account away is an access change, more than an email problem.
    (_ACCESS_WORDS, ("access", "identity", "account", "email", "mail")),
)
#: For an IT item that names neither.
_FALLBACK = ("access", "hardware", "service")
#: Words in a sub category that mean taking something back or away.
_LEAVING_WORDS = (
    "exit",
    "offboard",
    "leaver",
    "deactivat",
    "disable",
    "remov",
    "revok",
    "return",
    "collect",
    "recover",
)
_FAULT_WORDS = ("issue", "repair", "reset", "problem", "broken", "fault", "error", "not working")


def is_it_item(item: ClearanceItem) -> bool:
    """An IT department item HR set up, not an automatic "return this asset" line."""
    return item.asset_assignment_id is None and bool(_IT_DEPARTMENT.match(item.department or ""))


def title_of(description: str | None) -> str:
    """The item as it is named everywhere: its first paragraph, without items or notes."""
    return (description or "").split("\n\n", 1)[0].strip()


def items_of(description: str | None) -> list[str]:
    """The things to collect, as listed on the item."""
    for part in (description or "").split("\n\n")[1:]:
        if part.startswith(ITEMS_LABEL):
            return [i.strip() for i in part[len(ITEMS_LABEL) :].split(",") if i.strip()]
    return []


def ticket_state(item: ClearanceItem) -> dict[str, str | None]:
    """Where an IT item stands with the helpdesk: "sent", "failed" or None (not tried)."""
    if not is_it_item(item):
        return {"state": None, "ref": None, "reason": None}
    return state_of(item.description)


def pick_category(categories: dict[str, list[str]], title: str) -> tuple[str, str] | None:
    """The category for an IT item, by what its title names; a sub category only if one
    means taking something back or away (never "Laptop Issue")."""
    said = title.lower()
    wanted = next(
        (cats for words, cats in _TOPICS if any(w in said for w in words)),
        _FALLBACK,
    )
    for word in (*wanted, *_FALLBACK):
        for name, subs in categories.items():
            if word in name.lower():
                sub = next(
                    (
                        s
                        for s in subs
                        if any(w in s.lower() for w in _LEAVING_WORDS)
                        and not any(w in s.lower() for w in _FAULT_WORDS)
                    ),
                    "",
                )
                return name, sub
    return next(((name, "") for name in categories), None)


def _already_tried(item: ClearanceItem) -> bool:
    return BRAND in (item.description or "")


def _note(item: ClearanceItem, line: str) -> None:
    """Add what sending did after the item's title and items, within the column's size."""
    head = (item.description or "").rstrip()
    room = DESCRIPTION_LIMIT - len(head) - 2
    if room < len(line):
        line = line[: max(room, 0)]
    item.description = f"{head}\n\n{line}" if head else line


def _last_day(record: ExitRecord) -> date | None:
    return record.approved_last_working_day or record.requested_last_working_day


def _subject(employee: Employee, record: ExitRecord, item: ClearanceItem) -> str:
    last = _last_day(record)
    when = f"last day {last:%d %b}" if last else "last day to be confirmed"
    who = f"{employee.full_name} ({employee.employee_code})"
    return f"Leaver {who}, {when}: {title_of(item.description)}"[:200]


def _description(employee: Employee, record: ExitRecord, item: ClearanceItem, of: int) -> str:
    last = _last_day(record)
    lines = [
        f"{employee.full_name} ({employee.employee_code})"
        + (f", {employee.designation}," if employee.designation else "")
        + f" is leaving ({record.exit_type.word})."
        + (
            f" Last working day: {last:%d %b %Y}."
            if last
            else " The last working day is not set yet."
        ),
        "",
        f"IT item from their exit checklist in AskMiraa: {title_of(item.description)}.",
    ]
    items = items_of(item.description)
    if items:
        lines += ["", "Items to collect:", *(f"- {i}" for i in items)]
    if of > 1:
        lines += ["", f"One of {of} IT items for this leaver; each has its own ticket."]
    lines += ["", "Raised by AskMiraa when the exit was started."]
    return "\n".join(lines)[:5000]


async def send_it_items(
    session: AsyncSession,
    user: User,
    record: ExitRecord,
    employee: Employee,
    items: list[ClearanceItem],
    *,
    request: Request | None = None,
) -> dict[str, Any] | None:
    """Raise one helpdesk ticket per IT item not sent yet. None when there is nothing to send."""
    it = [i for i in items if is_it_item(i) and not _already_tried(i)]
    if not it:
        return None
    tenant = await session.get(Tenant, user.tenant_id)
    if tenant is None or not (tenant.linked_products or {}).get(PRODUCT):
        return None
    if await products.role_in(session, user, PRODUCT) is None:
        return None

    async def refused(item: ClearanceItem, reason: str) -> dict[str, Any]:
        title = title_of(item.description)
        _note(item, f"Not sent to {BRAND} ({reason[:200]}). Raise it there by hand.")
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            actor=user,
            action=AuditAction.UPDATE,
            entity_type="exit_record",
            entity_id=record.id,
            summary=(
                f"IT exit item '{title}' for {employee.employee_code} could not be sent "
                f"to {BRAND}: {reason}"
            )[:500],
            changes={"clearance_item_id": str(item.id), "item": title, "reason": reason},
            request=request,
        )
        return {"item": title, "sent": False, "reason": reason}

    try:
        options = await products.ask(session, user, PRODUCT, "options", {})
    except products.ProductUnavailableError as exc:
        return {"tickets": [await refused(item, str(exc)) for item in it]}
    categories = categories_of(options)

    results: list[dict[str, Any]] = []
    for item in it:
        title = title_of(item.description)
        chosen = pick_category(categories, title)
        if chosen is None:
            results.append(await refused(item, f"{BRAND} has no ticket categories set up."))
            continue
        category, sub = chosen
        params: dict[str, Any] = {
            "subject": _subject(employee, record, item),
            "description": _description(employee, record, item, len(it)),
            "category": category,
            "priority": "medium",
        }
        if sub:
            params["sub_category"] = sub
        try:
            answer = await products.act(session, user, PRODUCT, "create_ticket", params)
        except products.ProductUnavailableError as exc:
            results.append(await refused(item, str(exc)))
            continue
        ticket = answer.get("ticket") if isinstance(answer.get("ticket"), dict) else {}
        ref = str(ticket.get("ref") or "")[:12]
        _note(item, f"In {BRAND} as ticket #{ref}." if ref else f"Sent to {BRAND}.")
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            actor=user,
            action=AuditAction.UPDATE,
            entity_type="exit_record",
            entity_id=record.id,
            summary=(
                f"IT exit item '{title}' for {employee.employee_code} sent to {BRAND}"
                + (f" as ticket #{ref}" if ref else "")
            )[:500],
            changes={
                "helpdesk_ticket": ref or None,
                "clearance_item_id": str(item.id),
                "item": title,
                "category": category,
                "sub_category": sub or None,
            },
            request=request,
        )
        results.append({"item": title, "sent": True, "ref": ref, "category": category})
    return {"tickets": results}


async def send_again(
    session: AsyncSession,
    user: User,
    record: ExitRecord,
    employee: Employee,
    item: ClearanceItem,
    *,
    request: Request | None = None,
) -> dict[str, Any]:
    """Send one IT item now: one that failed, or never went. The caller commits."""
    before = item.description
    item.description = drop_failures(item.description) or title_of(before)
    result = await send_it_items(session, user, record, employee, [item], request=request)
    if result is None:
        item.description = before
        raise products.ProductUnavailableError(
            f"{BRAND} is not linked to your workspace, or you have no access to it."
        )
    return result["tickets"][0]


# ── Once the exit is saved ──────────────────────────────────────────────────

_PENDING: set[asyncio.Task[None]] = set()
_ONE_AT_A_TIME = asyncio.Lock()
#: Where the follow-up gets its own session (tests hand it theirs).
session_factory: Callable[[], Any] | None = None


def send_after_commit(
    session: AsyncSession, user: User, record: ExitRecord, items: list[ClearanceItem]
) -> None:
    """Raise the leaver's IT tickets once this transaction commits; nothing if it never does."""
    if not any(is_it_item(i) for i in items):
        return
    ids = (user.tenant_id, user.id, record.id)
    fired = [False]

    def committed(_session: Any) -> None:
        if fired[0]:
            return
        fired[0] = True
        job = asyncio.get_running_loop().create_task(_send_later(*ids))
        _PENDING.add(job)
        job.add_done_callback(_PENDING.discard)

    event.listen(session.sync_session, "after_commit", committed)


async def drain() -> None:
    """Wait for the tickets being raised (tests; a shutdown)."""
    while _PENDING:
        await asyncio.gather(*list(_PENDING), return_exceptions=True)


async def _send_later(tenant_id: uuid.UUID, user_id: uuid.UUID, exit_id: uuid.UUID) -> None:
    from app.db.session import get_session_factory

    try:
        factory = session_factory or get_session_factory()
        async with _ONE_AT_A_TIME, factory() as session:
            user = await session.scalar(
                select(User).where(User.id == user_id, User.tenant_id == tenant_id)
            )
            if user is None or not user.is_active:
                return
            record = await session.scalar(
                tenant_scoped(select(ExitRecord).where(ExitRecord.id == exit_id), ExitRecord, user)
            )
            if record is None or record.status is ExitStatus.CANCELLED:
                return  # rolled back after all, or cancelled meanwhile
            user.has_reports = await has_direct_reports(session, user)
            employee = await session.get(Employee, record.employee_id)
            items = (
                await session.scalars(
                    tenant_scoped(
                        select(ClearanceItem).where(
                            ClearanceItem.exit_record_id == record.id,
                            ClearanceItem.status == ClearanceStatus.PENDING,
                        ),
                        ClearanceItem,
                        user,
                    )
                )
            ).all()
            it = [i for i in items if is_it_item(i) and not _already_tried(i)]
            if employee is None or not it:
                return
            await send_it_items(session, user, record, employee, it)
            await session.commit()
    except Exception:  # the exit is saved; a ticket that failed is logged, not raised
        logger.exception("The IT tickets for exit %s could not be raised", exit_id)


async def send_item_to_helpdesk(
    session: AsyncSession, user: User, item_id: uuid.UUID, *, request: Request | None = None
) -> ClearanceItem:
    """HR sends one IT exit item to the helpdesk again (it failed, or never went)."""
    from fastapi import HTTPException, status

    from app.core import permissions

    permissions.require_hr(user, detail="Only HR sends exit items to the helpdesk.")
    item = await session.scalar(
        tenant_scoped(select(ClearanceItem).where(ClearanceItem.id == item_id), ClearanceItem, user)
    )
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    if not is_it_item(item):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Only IT items go to the helpdesk."
        )
    if item.status is not ClearanceStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This item is already signed off."
        )
    if ticket_state(item)["state"] == "sent":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"This item is already in {BRAND}."
        )
    record = await session.get(ExitRecord, item.exit_record_id)
    if record is None or record.status is ExitStatus.CANCELLED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This exit was cancelled.")
    employee = await session.get(Employee, record.employee_id)
    if employee is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")
    user.has_reports = await has_direct_reports(session, user)
    try:
        await send_again(session, user, record, employee, item, request=request)
    except products.ProductUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return item
