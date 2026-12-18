"""A joiner's IT tasks, sent to CGB Helpdesk when it is linked.

Onboarding gives IT its own tasks (a laptop, a work email, VPN access). With the
helpdesk linked, that is where the IT team works, so starting a joiner's
onboarding raises **one helpdesk ticket per IT task**, as the HR person who
started it, through the helpdesk's own rules (products.act, use=act, kind
``create_ticket``). Separate tickets let different people in IT pick up the
laptop and the email, and close each when it is done. Each ticket goes in the
category its task's title points to (a laptop under hardware, an email under
access or email), and its number is written on its own task so HR and IT see
the same thing.

The tickets are raised only once the onboarding is saved (after the commit, in a
session of its own): a joiner whose save fails — an email that already signs
in, a double click — leaves no ticket behind, and saving again raises each
ticket once, not twice. An IT task that already carries its ticket (or the note
that it could not be sent) is never sent again.

Onboarding never waits on the helpdesk: if it cannot be reached or refuses, the
plan still starts, each IT task says so, and the audit log records why.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from fastapi import Request
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import has_direct_reports, tenant_scoped
from app.models.audit import AuditAction
from app.models.employee import Employee
from app.models.onboarding import (
    OnboardingOwnerType,
    OnboardingPlan,
    OnboardingPlanStatus,
    OnboardingTask,
)
from app.models.tenant import Tenant
from app.models.user import User
from app.services import audit
from app.services.products import data as products
from app.services.products.catalogue import PRODUCTS

__all__ = [
    "BRAND",
    "PRODUCT",
    "categories_of",
    "drain",
    "drop_failures",
    "pick_category",
    "send_after_commit",
    "send_again",
    "send_it_tasks",
    "state_of",
    "ticket_state",
    "with_items",
]

logger = logging.getLogger("askmira.onboarding.helpdesk")

PRODUCT = "helpdesk"
BRAND = PRODUCTS[PRODUCT].brand


@dataclass(frozen=True, slots=True)
class _Topic:
    """What an IT task is about, told by words in its title, and where it is filed."""

    #: Words in the task's title (or instructions) that mean this topic.
    task_words: tuple[str, ...]
    #: Words in a helpdesk category, or one of its sub categories, best first.
    category_words: tuple[str, ...]
    #: Sub categories that mean setting this up for someone new, best first.
    sub_words: tuple[str, ...]


#: Checked in order: a task that names both a laptop and an email files as hardware.
_TOPICS: tuple[_Topic, ...] = (
    _Topic(
        task_words=(
            "laptop",
            "desktop",
            "computer",
            "hardware",
            "device",
            "monitor",
            "phone",
            "equipment",
            "asset",
        ),
        category_words=("laptop", "hardware", "equipment", "asset", "device"),
        sub_words=("new", "provision", "setup", "set up", "onboard", "laptop"),
    ),
    _Topic(
        task_words=(
            "email",
            "e-mail",
            "mail",
            "account",
            "login",
            "access",
            "vpn",
            "software",
            "licen",
            "tool",
        ),
        category_words=("email", "mail", "account", "access", "software"),
        sub_words=("email", "mail", "account", "new", "create", "setup", "access"),
    ),
)

#: For an IT task that names neither: whatever fits setting up a new joiner.
_ONBOARDING = _Topic(
    task_words=(),
    category_words=("onboard", "joiner", "access", "hardware", "laptop", "equipment", "asset"),
    sub_words=("onboard", "joiner", "new", "setup", "set up", "provision", "laptop"),
)


#: Words in a sub category that mean setting something up, not fixing it.
_SETUP_WORDS = ("new", "create", "setup", "set up", "provision", "onboard", "joiner")
#: Words in a sub category that mean fixing something: never a new joiner's setup.
_FAULT_WORDS = ("issue", "repair", "reset", "problem", "broken", "fault", "error")


def _sub(
    subs: list[str],
    own: tuple[str, ...],
    topic: _Topic,
    named: str,
    purpose: tuple[str, ...] = _SETUP_WORDS,
) -> str:
    """The sub category for this: what the task names, for its purpose (someone new)."""
    usable = [s for s in subs if not any(w in s.lower() for w in _FAULT_WORDS)]
    for wanted in (
        # "New Laptop" for a laptop task, over "Laptop Issue"; "Deactivate email" on exit.
        lambda s: any(w in s for w in own) and any(w in s for w in purpose),
        # "VPN" for a VPN task, over "Email".
        lambda s: any(w in s for w in own),
    ):
        found = next((s for s in usable if wanted(s.lower())), None)
        if found:
            return found
    return next((s for w in topic.sub_words for s in usable if w in s.lower()), named)


def _match(
    categories: dict[str, list[str]],
    topic: _Topic,
    own: tuple[str, ...] = (),
    purpose: tuple[str, ...] = _SETUP_WORDS,
) -> tuple[str, str] | None:
    """The first category (or sub category) to carry one of the task's own words, then
    one of the topic's."""
    for word in (*own, *topic.category_words):
        for name, subs in categories.items():
            named = next((s for s in subs if word in s.lower()), "")
            if word in name.lower() or named:
                return name, _sub(subs, own, topic, named, purpose)
    return None


def pick_category(
    categories: dict[str, list[str]],
    texts: tuple[str, ...],
    *,
    purpose: tuple[str, ...] = _SETUP_WORDS,
    fallback: _Topic = _ONBOARDING,
) -> tuple[str, str] | None:
    """The category (and sub category) that fits an IT task best.

    By the first of ``texts`` that names something (its title, then its
    instructions): a laptop under hardware, an email under email or access, in
    the sub category for its ``purpose`` (setting up, or taking away on exit).
    Failing that, the ``fallback`` topic; failing that, the first category.
    """
    for text in texts:
        said = text.lower()
        for topic in _TOPICS:
            own = tuple(word for word in topic.task_words if word in said)
            if own:
                found = _match(categories, topic, own, purpose)
                if found:
                    return found
    return _match(categories, fallback, (), purpose) or next(
        ((name, "") for name in categories), None
    )


def _pick_category(
    categories: dict[str, list[str]], task: OnboardingTask | None = None
) -> tuple[str, str] | None:
    """The category for a joiner's IT task: what it names, set up for someone new."""
    texts = (task.title, task.description or "") if task is not None else ()
    return pick_category(categories, texts)


def categories_of(options: dict[str, Any]) -> dict[str, list[str]]:
    """The helpdesk's ticket categories and their sub categories, from its options."""
    return {
        str(c.get("name")): [str(s) for s in c.get("sub_categories") or []]
        for c in options.get("categories") or []
        if isinstance(c, dict) and c.get("name")
    }


#: How the things to hand over (or collect) sit in an IT task's instructions.
ITEMS_LABEL = "Items:"


def with_items(text: str | None, items: list[str], *, limit: int | None = None) -> str | None:
    """``text`` with the list of items appended ("Items: Laptop, Charger"), within ``limit``."""
    clean = [" ".join(i.split())[:80] for i in items if i and i.strip()]
    clean = list(dict.fromkeys(clean))
    if not clean:
        return text
    # A list already there (the checklist's own) is replaced, not repeated.
    kept = [part for part in (text or "").split("\n\n") if not part.strip().startswith(ITEMS_LABEL)]
    head = "\n\n".join(kept).rstrip()
    line = f"{ITEMS_LABEL} {', '.join(clean)}"
    if limit is not None:
        room = limit - len(head) - (2 if head else 0)
        if room < len(ITEMS_LABEL) + 4:
            return text
        if len(line) > room:
            line = line[: room - 1].rstrip(", ") + "…"
    return f"{head}\n\n{line}" if head else line


def _subject(employee: Employee, joining: date, task: OnboardingTask) -> str:
    return (
        f"New joiner {employee.full_name} ({employee.employee_code}), {joining:%d %b}: {task.title}"
    )[:200]


def _description(employee: Employee, joining: date, task: OnboardingTask, of: int) -> str:
    lines = [
        f"{employee.full_name} ({employee.employee_code}) joins on {joining:%d %b %Y}"
        + (f" as {employee.designation}" if employee.designation else "")
        + ".",
        "",
        f"IT task from their onboarding checklist in AskMiraa: {task.title} "
        f"(due {task.due_date:%d %b %Y}).",
    ]
    if task.description:
        lines.append(task.description.strip()[:1000])
    if of > 1:
        lines += ["", f"One of {of} IT tasks for this joiner; each has its own ticket."]
    lines += ["", "Raised by AskMiraa when HR started the onboarding."]
    return "\n".join(lines)[:5000]


def _note(task: OnboardingTask, line: str) -> None:
    task.description = f"{task.description.rstrip()}\n\n{line}" if task.description else line


def _already_tried(task: OnboardingTask) -> bool:
    """The task carries its ticket, or the note that it could not be sent."""
    return BRAND in (task.description or "")


_SENT = re.compile(
    rf"In {re.escape(BRAND)} as ticket #(?P<ref>[^\s.]+)\.|Sent to {re.escape(BRAND)}\."
)
_FAILED = re.compile(
    rf"Not sent to {re.escape(BRAND)} \((?P<reason>.*)\)\. Raise it there by hand\."
)


def state_of(text: str | None) -> dict[str, str | None]:
    """Where a task stands with the helpdesk, from the notes sending left in ``text``.

    "sent" (with the ticket's number when the helpdesk gave one), "failed" (with
    its reason), or None. The last note wins.
    """
    last: dict[str, str | None] = {"state": None, "ref": None, "reason": None}
    for line in (text or "").splitlines():
        if sent := _SENT.search(line):
            last = {"state": "sent", "ref": sent.group("ref"), "reason": None}
        elif failed := _FAILED.search(line):
            last = {"state": "failed", "ref": None, "reason": failed.group("reason")}
    return last


def drop_failures(text: str | None) -> str | None:
    """``text`` without its "not sent" notes: for a task about to be sent again."""
    kept = [part for part in (text or "").split("\n\n") if not _FAILED.search(part)]
    return "\n\n".join(kept).strip() or None


def ticket_state(task: OnboardingTask) -> dict[str, str | None]:
    """Where an IT task stands with the helpdesk, from the note sending left on it.

    ``state`` is "sent" (with the ticket's number when the helpdesk gave one),
    "failed" (with the helpdesk's reason), or None: not an IT task, the helpdesk
    not linked when the plan started, or not tried yet. The last note wins, so a
    task sent again after a failure reads as sent.
    """
    if task.owner_type is not OnboardingOwnerType.IT:
        return {"state": None, "ref": None, "reason": None}
    return state_of(task.description)


def _drop_failures(task: OnboardingTask) -> None:
    """Take the "not sent" notes off a task about to be sent again."""
    task.description = drop_failures(task.description)


async def send_again(
    session: AsyncSession,
    user: User,
    plan: OnboardingPlan,
    employee: Employee,
    task: OnboardingTask,
    *,
    request: Request | None = None,
) -> dict[str, Any]:
    """Send one IT task to the helpdesk now: one that failed, or that never went.

    Its old "not sent" note is replaced by the outcome. The caller commits.
    """
    before = task.description
    _drop_failures(task)
    result = await send_it_tasks(session, user, plan, employee, [task], request=request)
    if result is None:
        task.description = before
        raise products.ProductUnavailableError(
            f"{BRAND} is not linked to your workspace, or you have no access to it."
        )
    return result["tickets"][0]


async def send_it_tasks(
    session: AsyncSession,
    user: User,
    plan: OnboardingPlan,
    employee: Employee,
    tasks: list[OnboardingTask],
    *,
    request: Request | None = None,
) -> dict[str, Any] | None:
    """Raise one helpdesk ticket per IT task not sent yet. None when there is nothing to send.

    Each task stands alone: one the helpdesk refuses is noted as not sent, and
    the others still go.
    """
    it = [t for t in tasks if t.owner_type is OnboardingOwnerType.IT and not _already_tried(t)]
    if not it:
        return None
    tenant = await session.get(Tenant, user.tenant_id)
    if tenant is None or not (tenant.linked_products or {}).get(PRODUCT):
        return None
    if await products.role_in(session, user, PRODUCT) is None:
        return None

    async def refused(task: OnboardingTask, reason: str) -> dict[str, Any]:
        _note(task, f"Not sent to {BRAND} ({reason}). Raise it there by hand.")
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            actor=user,
            action=AuditAction.UPDATE,
            entity_type="onboarding_plan",
            entity_id=plan.id,
            summary=(
                f"IT task '{task.title}' for {employee.employee_code} could not be sent "
                f"to {BRAND}: {reason}"
            )[:500],
            changes={"task_id": str(task.id), "task": task.title, "reason": reason},
            request=request,
        )
        return {"task": task.title, "sent": False, "reason": reason}

    try:
        options = await products.ask(session, user, PRODUCT, "options", {})
    except products.ProductUnavailableError as exc:
        return {"tickets": [await refused(task, str(exc)) for task in it]}
    categories = categories_of(options)

    results: list[dict[str, Any]] = []
    for task in it:
        chosen = _pick_category(categories, task)
        if chosen is None:
            results.append(await refused(task, f"{BRAND} has no ticket categories set up."))
            continue
        category, sub = chosen
        params: dict[str, Any] = {
            "subject": _subject(employee, plan.joining_date, task),
            "description": _description(employee, plan.joining_date, task, len(it)),
            "category": category,
            "priority": "medium",
        }
        if sub:
            params["sub_category"] = sub
        try:
            answer = await products.act(session, user, PRODUCT, "create_ticket", params)
        except products.ProductUnavailableError as exc:
            results.append(await refused(task, str(exc)))
            continue

        ticket = answer.get("ticket") if isinstance(answer.get("ticket"), dict) else {}
        ref = str(ticket.get("ref") or "")[:12]
        _note(task, f"In {BRAND} as ticket #{ref}." if ref else f"Sent to {BRAND}.")
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            actor=user,
            action=AuditAction.UPDATE,
            entity_type="onboarding_plan",
            entity_id=plan.id,
            summary=(
                f"IT task '{task.title}' for {employee.employee_code} sent to {BRAND}"
                + (f" as ticket #{ref}" if ref else "")
            )[:500],
            changes={
                "helpdesk_ticket": ref or None,
                "task_id": str(task.id),
                "task": task.title,
                "category": category,
                "sub_category": sub or None,
            },
            request=request,
        )
        results.append({"task": task.title, "sent": True, "ref": ref, "category": category})
    return {"tickets": results}


# ── Once the onboarding is saved ────────────────────────────────────────────

_PENDING: set[asyncio.Task[None]] = set()
#: One at a time: a plan is checked for its ticket before another is raised.
_ONE_AT_A_TIME = asyncio.Lock()
#: Where the follow-up gets its own session (tests hand it theirs).
session_factory: Callable[[], Any] | None = None


def send_after_commit(
    session: AsyncSession, user: User, plan: OnboardingPlan, tasks: list[OnboardingTask]
) -> None:
    """Raise the joiner's IT ticket once this transaction commits; nothing if it never does."""
    if not any(t.owner_type is OnboardingOwnerType.IT for t in tasks):
        return
    ids = (user.tenant_id, user.id, plan.id)
    sync = session.sync_session
    fired = [False]

    def committed(_session: Any) -> None:
        if fired[0]:
            return
        fired[0] = True
        job = asyncio.get_running_loop().create_task(_send_later(*ids))
        _PENDING.add(job)
        job.add_done_callback(_PENDING.discard)

    event.listen(sync, "after_commit", committed)


async def drain() -> None:
    """Wait for the tickets being raised (tests; a shutdown)."""
    while _PENDING:
        await asyncio.gather(*list(_PENDING), return_exceptions=True)


async def _send_later(tenant_id: uuid.UUID, user_id: uuid.UUID, plan_id: uuid.UUID) -> None:
    from app.db.session import get_session_factory

    try:
        factory = session_factory or get_session_factory()
        async with _ONE_AT_A_TIME, factory() as session:
            user = await session.scalar(
                select(User).where(User.id == user_id, User.tenant_id == tenant_id)
            )
            if user is None or not user.is_active:
                return
            plan = await session.scalar(
                tenant_scoped(
                    select(OnboardingPlan).where(OnboardingPlan.id == plan_id), OnboardingPlan, user
                )
            )
            if plan is None or plan.status is not OnboardingPlanStatus.IN_PROGRESS:
                return  # rolled back after all, or cancelled meanwhile
            user.has_reports = await has_direct_reports(session, user)
            employee = await session.get(Employee, plan.employee_id)
            tasks = list(
                (
                    await session.scalars(
                        tenant_scoped(
                            select(OnboardingTask).where(OnboardingTask.plan_id == plan.id),
                            OnboardingTask,
                            user,
                        )
                    )
                ).all()
            )
            it = [
                t for t in tasks if t.owner_type is OnboardingOwnerType.IT and not _already_tried(t)
            ]
            if employee is None or not it:
                return  # each IT task sent (or tried) already
            await send_it_tasks(session, user, plan, employee, it)
            await session.commit()
    except Exception:  # the onboarding is saved; a ticket that failed is logged, not raised
        logger.exception("The IT ticket for onboarding plan %s could not be raised", plan_id)
