"""Whose a waiting leave, comp-off or attendance request is. DB-facing.

Such a request is between the person and their approver: the line manager, or
whoever the workspace's approval rules name, or the person they handed their
approvals to. Being an admin or a sub-admin gives no part in it: not to decide
it, and not to see it. HR corrects attendance by marking the day itself, which
settles a correction waiting on it, and sees a request once it is decided.

One exception, so that nobody waits forever: HR takes a request nobody else
can. That is an HR step, a person with no manager, or an approver who has left
or cannot sign in. `rules.whose_turn` is that test, and everything here uses it.

`hidden_*` are for reads. They return the ids a caller must not be shown, and
are empty for anybody who is not HR: what a manager sees is already limited to
their reporting line.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions
from app.core.deps import tenant_scoped
from app.models.attendance import AttendanceRegularisation, RegularisationStatus
from app.models.employee import Employee
from app.models.leave import (
    CompOffRequest,
    CompOffStatus,
    LeaveRequest,
    LeaveRequestStatus,
)
from app.models.user import User
from app.services.approvals import rules

__all__ = [
    "corrections_to_decide",
    "hidden_comp_off",
    "hidden_corrections",
    "hidden_leave",
]


@dataclass(frozen=True, slots=True)
class _Waiting:
    id: uuid.UUID
    employee_id: uuid.UUID
    #: Who it waits on now. None: nobody is named, so it is HR's.
    approver: uuid.UUID | None
    chain: list[dict[str, Any]] = field(default_factory=list)


def _took_part(chain: Iterable[dict[str, Any]], user: User) -> bool:
    """Named on one of its steps, or already decided one."""
    me = str(user.id)
    return any(
        me in (step.get("approver_user_id"), step.get("decided_by_user_id")) for step in chain
    )


async def _hidden(session: AsyncSession, user: User, rows: Sequence[_Waiting]) -> set[uuid.UUID]:
    others = [r for r in rows if user.employee_id is None or r.employee_id != user.employee_id]
    is_theirs = await rules.whose_turn(session, user, [r.approver for r in others])
    return {r.id for r in others if not is_theirs(r.approver) and not _took_part(r.chain, user)}


# ── Leave and comp-off ──────────────────────────────────────────────────────


async def hidden_leave(
    session: AsyncSession, user: User, *, employee_id: uuid.UUID | None = None
) -> set[uuid.UUID]:
    """Pending leave requests this admin or sub-admin is not to see."""
    if not permissions.is_hr(user):
        return set()
    stmt = select(LeaveRequest.id, LeaveRequest.employee_id, LeaveRequest.approval_chain).where(
        LeaveRequest.status == LeaveRequestStatus.PENDING
    )
    if employee_id is not None:
        stmt = stmt.where(LeaveRequest.employee_id == employee_id)
    found = (await session.execute(tenant_scoped(stmt, LeaveRequest, user))).all()
    return await _hidden(
        session,
        user,
        [
            _Waiting(id_, person, rules.chain_first_named(chain or []), list(chain or []))
            for id_, person, chain in found
        ],
    )


async def hidden_comp_off(
    session: AsyncSession, user: User, *, employee_id: uuid.UUID | None = None
) -> set[uuid.UUID]:
    """Pending comp-off claims this admin or sub-admin is not to see."""
    if not permissions.is_hr(user):
        return set()
    stmt = select(
        CompOffRequest.id, CompOffRequest.employee_id, CompOffRequest.approver_user_id
    ).where(CompOffRequest.status == CompOffStatus.PENDING)
    if employee_id is not None:
        stmt = stmt.where(CompOffRequest.employee_id == employee_id)
    found = (await session.execute(tenant_scoped(stmt, CompOffRequest, user))).all()
    return await _hidden(
        session, user, [_Waiting(id_, person, approver) for id_, person, approver in found]
    )


# ── Attendance corrections ──────────────────────────────────────────────────


async def _correction_rows(
    session: AsyncSession, user: User, regularisations: Sequence[AttendanceRegularisation]
) -> list[_Waiting]:
    """Each pending correction with who it waits on.

    The chain's current step. A request from before chains has none, and waits
    on the person's direct manager.
    """
    unchained = {r.employee_id for r in regularisations if not r.approval_chain}
    managers: dict[uuid.UUID, uuid.UUID] = {}
    if unchained:
        # Past a sub-admin's department scope: a manager outside it is still the
        # manager, and must not look like nobody (which would make it HR's).
        stmt = (
            select(Employee.id, User.id)
            .join(User, User.employee_id == Employee.manager_id)
            .where(Employee.id.in_(unchained), User.is_active.is_(True))
            .execution_options(hr_scope_bypass=True)
        )
        for person, login in (
            await session.execute(tenant_scoped(tenant_scoped(stmt, Employee, user), User, user))
        ).all():
            # A manager with two logins may decide from either.
            if person not in managers or login == user.id:
                managers[person] = login
    return [
        _Waiting(
            r.id,
            r.employee_id,
            rules.chain_first_named(r.approval_chain)
            if r.approval_chain
            else managers.get(r.employee_id),
            list(r.approval_chain or []),
        )
        for r in regularisations
    ]


async def corrections_to_decide(
    session: AsyncSession, user: User, regularisations: Sequence[AttendanceRegularisation]
) -> set[uuid.UUID]:
    """Which of these pending corrections are the caller's to decide. Never their own."""
    rows = [
        r
        for r in await _correction_rows(session, user, regularisations)
        if user.employee_id is None or r.employee_id != user.employee_id
    ]
    is_theirs = await rules.whose_turn(session, user, [r.approver for r in rows])
    return {r.id for r in rows if is_theirs(r.approver)}


async def hidden_corrections(
    session: AsyncSession, user: User, *, employee_ids: Collection[uuid.UUID] | None = None
) -> set[uuid.UUID]:
    """Pending attendance corrections this admin or sub-admin is not to see."""
    if not permissions.is_hr(user):
        return set()
    stmt = select(AttendanceRegularisation).where(
        AttendanceRegularisation.status == RegularisationStatus.PENDING
    )
    if employee_ids is not None:
        stmt = stmt.where(AttendanceRegularisation.employee_id.in_(employee_ids))
    found = (await session.scalars(tenant_scoped(stmt, AttendanceRegularisation, user))).all()
    return await _hidden(session, user, await _correction_rows(session, user, found))
