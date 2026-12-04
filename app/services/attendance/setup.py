"""Shifts, rosters, assignments and geofenced work locations (slice 02 sections 1-2).

The configuration attendance is computed against.

Assignments are effective-dated. A new assignment closes the open one on the day
before it starts, so a historical day keeps evaluating against the shift that
was in force then. One that would start on or before a later assignment is
refused rather than overlapping it: two shifts on one day is a day nobody can
compute.

Editing a shift changes nothing already computed. The days move only when they
are recomputed, and a locked payroll period cannot be recomputed without an
audited unlock — which is the guard against a shift edit quietly rewriting a
month that has been paid.
"""

from __future__ import annotations

import uuid
from datetime import date, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import HTTPException, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import tenant_scoped
from app.models.attendance import (
    AttendancePeriodLock,
    ProjectShift,
    PunchExemption,
    Roster,
    RosterAssignment,
    RosterDay,
    Shift,
    ShiftAssignment,
    WorkLocation,
    pattern_off_on,
    shift_off_on,
)
from app.models.audit import AuditAction
from app.models.employee import Employee
from app.models.org import Location
from app.models.tenant import Tenant
from app.models.timesheets import Project
from app.models.user import User, UserRole
from app.schemas.attendance import (
    AssignmentRead,
    AttendanceSettings,
    AttendanceSettingsRead,
    ProjectShiftRead,
    ProjectShiftSet,
    ProjectShiftStep,
    PunchExemptionCreate,
    PunchExemptionEnd,
    PunchExemptionList,
    PunchExemptionRead,
    RosterAssignmentCreate,
    RosterCreate,
    RosterUpdate,
    ShiftAssignmentCreate,
    ShiftCreate,
    ShiftUpdate,
    WorkLocationCreate,
    WorkLocationPin,
)
from app.services import audit
from app.services.attendance import qualifications

_SHIFT_FIELDS = (
    "name",
    "start_time",
    "end_time",
    "break_minutes",
    "grace_in_minutes",
    "grace_out_minutes",
    "half_day_threshold_minutes",
    "full_day_threshold_minutes",
    "is_night_shift",
    "weekly_off_days",
    "alternate_off_weeks",
    "allowance_per_day",
    "allowance_name",
    "min_headcount",
    "location_id",
    "work_area",
)


async def _check_site(session: AsyncSession, user: User, location_id: uuid.UUID | None) -> None:
    if location_id is None:
        return
    from app.models.org import Location

    found = await session.scalar(
        tenant_scoped(select(Location.id).where(Location.id == location_id), Location, user)
    )
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="That location is not one of this workspace's.",
        )


def _not_found(what: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{what} not found")


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)


def _snapshot(shift: Shift) -> dict[str, Any]:
    out: dict[str, Any] = {"code": shift.code, "active": shift.active}
    for field in _SHIFT_FIELDS:
        value = getattr(shift, field)
        if isinstance(value, time):
            value = value.isoformat()
        elif isinstance(value, Decimal | uuid.UUID):
            value = str(value)
        out[field] = value
    out["required_course_ids"] = list(shift.required_course_ids or [])
    out["calendar_days"] = dict(shift.calendar_days or {})
    return out


async def _calendar(
    session: AsyncSession, user: User, data: ShiftCreate | ShiftUpdate
) -> dict[str, str]:
    """The dates HR decided, as stored. One from today on that only repeats the
    pattern is dropped; a past one is kept, so a later change of pattern cannot
    reach back and change it."""
    from app.services.attendance import service as attendance_service

    today = await attendance_service.local_today(session, user)
    return {
        day.isoformat(): choice
        for day, choice in sorted(data.calendar_days.items())
        if day < today or (choice == "off") != pattern_off_on(data, day)
    }


async def _refuse_locked_dates(
    session: AsyncSession, user: User, shift: Shift, data: ShiftUpdate, calendar: dict[str, str]
) -> None:
    """A calendar change never reaches a day payroll has already used.

    Asked before the shift is touched, so a refusal leaves nothing half-changed.
    """
    from app.services.attendance import service as attendance_service

    after = SimpleNamespace(
        weekly_off_days=data.weekly_off_days,
        alternate_off_weeks=data.alternate_off_weeks,
        calendar_days=calendar,
    )
    before = shift.calendar_days or {}
    for day in sorted({*before, *calendar}):
        on = date.fromisoformat(day)
        if before.get(day) == calendar.get(day) or shift_off_on(shift, on) == shift_off_on(
            after, on
        ):
            continue
        lock = await attendance_service._any_lock_overlapping(session, user, on, on)
        if lock is not None:
            raise _conflict(
                f"{on:%d %b %Y} is in a locked attendance period ({lock.period_start:%d %b} to "
                f"{lock.period_end:%d %b %Y}), so it cannot be changed on the calendar."
            )


# ── Shifts ──────────────────────────────────────────────────────────────────


async def list_shifts(
    session: AsyncSession, user: User, *, include_inactive: bool = False
) -> list[Shift]:
    stmt = select(Shift).order_by(Shift.code)
    if not include_inactive:
        stmt = stmt.where(Shift.active.is_(True))
    return list((await session.scalars(tenant_scoped(stmt, Shift, user))).all())


async def _shift(session: AsyncSession, user: User, shift_id: uuid.UUID) -> Shift:
    row = await session.scalar(
        tenant_scoped(select(Shift).where(Shift.id == shift_id), Shift, user)
    )
    if row is None:
        raise _not_found("Shift")
    return row


async def create_shift(
    session: AsyncSession, user: User, data: ShiftCreate, request: Request | None = None
) -> Shift:
    code = data.code.upper()
    duplicate = await session.scalar(
        tenant_scoped(select(Shift.id).where(Shift.code == code), Shift, user)
    )
    if duplicate is not None:
        raise _conflict(f"A shift with code {code} already exists")
    await _check_site(session, user, data.location_id)
    data.work_area = (data.work_area or "").strip() or None

    # The first shift a workspace creates becomes its default, so people with
    # no assignment are judged against something from day one. HR can move the
    # default to another shift at any time.
    has_default = await session.scalar(
        tenant_scoped(select(Shift.id).where(Shift.is_default.is_(True)), Shift, user)
    )
    shift = Shift(
        tenant_id=user.tenant_id,
        code=code,
        active=True,
        is_default=has_default is None,
        **{field: getattr(data, field) for field in _SHIFT_FIELDS},
        calendar_days=await _calendar(session, user, data),
        required_course_ids=await qualifications.check_course_ids(
            session, user, data.required_course_ids
        ),
    )
    session.add(shift)
    await session.flush()
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="shift",
        entity_id=shift.id,
        actor=user,
        changes=_snapshot(shift),
        summary=f"Created shift {code} ({data.start_time}-{data.end_time})",
        request=request,
    )
    await session.commit()
    await session.refresh(shift)
    return shift


async def update_shift(
    session: AsyncSession,
    user: User,
    shift_id: uuid.UUID,
    data: ShiftUpdate,
    request: Request | None = None,
) -> Shift:
    shift = await _shift(session, user, shift_id)
    before = _snapshot(shift)
    await _check_site(session, user, data.location_id)
    data.work_area = (data.work_area or "").strip() or None
    if not data.active:
        await _refuse_retiring_project_shift(session, user, shift)
    # Left out (an older client): the calendar stays as it is.
    calendar = None
    if "calendar_days" in data.model_fields_set:
        calendar = await _calendar(session, user, data)
        await _refuse_locked_dates(session, user, shift, data, calendar)
    for field in _SHIFT_FIELDS:
        setattr(shift, field, getattr(data, field))
    if calendar is not None:
        shift.calendar_days = calendar
    shift.required_course_ids = await qualifications.check_course_ids(
        session, user, data.required_course_ids
    )
    shift.active = data.active
    if not shift.active and shift.is_default:
        raise _conflict(
            "This is the default shift. Make another shift the default before deactivating it."
        )
    after = _snapshot(shift)

    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="shift",
        entity_id=shift.id,
        actor=user,
        changes={"before": before, "after": after},
        summary=(
            f"Updated shift {shift.code}. Days already computed keep their values "
            "until recomputed; a locked period needs an audited unlock first."
        ),
        request=request,
    )
    await session.commit()
    await session.refresh(shift)
    return shift


async def _refuse_retiring_project_shift(session: AsyncSession, user: User, shift: Shift) -> None:
    """A shift a project works now, or will, stays active."""
    from app.services.attendance import service as attendance_service

    today = await attendance_service.local_today(session, user)
    names = [
        project.name
        for project, steps in await _project_steps(session, user)
        if any(
            step.shift_id == shift.id
            for step in (
                *(s for s in steps if s.effective_from > today),
                *[s for s in steps if s.effective_from <= today][:1],
            )
        )
    ]
    if names:
        raise _conflict(
            f"{', '.join(sorted(names))} {'works' if len(names) == 1 else 'work'} this shift. "
            "Give the project another shift under Assignments before deactivating it."
        )


async def set_default_shift(
    session: AsyncSession, user: User, shift_id: uuid.UUID, request: Request | None = None
) -> Shift:
    """Make one shift the workspace default; the previous default stops being it."""
    shift = await _shift(session, user, shift_id)
    if not shift.active:
        raise _conflict("An inactive shift cannot be the default.")
    previous = (
        await session.scalars(
            tenant_scoped(
                select(Shift).where(Shift.is_default.is_(True), Shift.id != shift.id),
                Shift,
                user,
            )
        )
    ).all()
    for row in previous:
        row.is_default = False
    await session.flush()
    shift.is_default = True
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="shift",
        entity_id=shift.id,
        actor=user,
        changes={
            "is_default": {"from": False, "to": True},
            "previous_default": [row.code for row in previous],
        },
        summary=(
            f"Made {shift.code} the default shift. It applies to anyone without a shift or "
            "roster assignment; days already computed keep their values until recomputed."
        ),
        request=request,
    )
    await session.commit()
    await session.refresh(shift)
    return shift


# ── Project shifts ──────────────────────────────────────────────────────────


async def _project_steps(
    session: AsyncSession, user: User
) -> list[tuple[Project, list[ProjectShift]]]:
    """Every project with its shifts, the latest start first."""
    steps: dict[uuid.UUID, list[ProjectShift]] = {}
    for row in (
        await session.scalars(
            tenant_scoped(
                select(ProjectShift).order_by(ProjectShift.effective_from.desc()),
                ProjectShift,
                user,
            )
        )
    ).all():
        steps.setdefault(row.project_id, []).append(row)
    projects = (
        await session.scalars(tenant_scoped(select(Project).order_by(Project.name), Project, user))
    ).all()
    return [(project, steps.get(project.id, [])) for project in projects]


def _project_shift_read(
    project: Project, steps: list[ProjectShift], headcount: int
) -> ProjectShiftRead:
    return ProjectShiftRead(
        project_id=project.id,
        code=project.code,
        name=project.name,
        active=project.active,
        headcount=headcount,
        steps=[
            ProjectShiftStep(effective_from=step.effective_from, shift_id=step.shift_id)
            for step in steps
        ],
    )


async def list_project_shifts(session: AsyncSession, user: User) -> list[ProjectShiftRead]:
    """Each project's shift over time. A closed project is listed only while
    somebody is still on it."""
    from app.services.timesheets import project_headcounts

    counts = await project_headcounts(session, user)
    return [
        _project_shift_read(project, steps, counts.get(project.id, 0))
        for project, steps in await _project_steps(session, user)
        if project.active or counts.get(project.id, 0)
    ]


async def set_project_shift(
    session: AsyncSession,
    user: User,
    project_id: uuid.UUID,
    data: ProjectShiftSet,
    request: Request | None = None,
) -> ProjectShiftRead:
    """The shift a project's people work from a date, or the company's again.

    The date may be in the past while its month is open (the days change when
    recomputed), never inside a locked period and never before a step that has
    already started. Anything scheduled on or after it is replaced.
    """
    from app.services.attendance import service as attendance_service
    from app.services.timesheets import project_headcounts

    # Two changes to one project take turns, each starting from the other.
    locked = await session.scalar(
        tenant_scoped(
            select(Project.id).where(Project.id == project_id).with_for_update(), Project, user
        )
    )
    found = next(
        (pair for pair in await _project_steps(session, user) if pair[0].id == locked), None
    )
    if found is None:
        raise _not_found("Project")
    project, steps = found
    shift = None
    if data.shift_id is not None:
        shift = await _shift(session, user, data.shift_id)
        if not shift.active:
            raise _unprocessable(f"Shift {shift.code} is inactive. Choose an active one.")
        if shift.location_id is not None or shift.required_course_ids:
            raise _unprocessable(
                f"Shift {shift.code} is for one site or needs courses, so it is given person "
                "by person under Assignments. Choose another shift for the whole project."
            )
    start = data.effective_from
    await attendance_service.require_open_from(session, user, start)
    today = await attendance_service.local_today(session, user)
    later = next((s for s in steps if start < s.effective_from <= today), None)
    if later is not None:
        raise _conflict(
            f"{project.name} already has a change from {later.effective_from:%d %b %Y}. "
            "Choose that day or later."
        )

    replaced = [s for s in steps if s.effective_from >= start]
    kept = [s for s in steps if s.effective_from < start]
    in_force = kept[0].shift_id if kept else None
    for step in replaced:
        await session.delete(step)
    await session.flush()
    if in_force != data.shift_id:
        row = ProjectShift(
            tenant_id=user.tenant_id,
            project_id=project.id,
            shift_id=data.shift_id,
            effective_from=start,
        )
        session.add(row)
        await session.flush()
        await session.refresh(row)
        kept = [row, *kept]
    elif not replaced:
        counts = await project_headcounts(session, user)
        return _project_shift_read(project, steps, counts.get(project.id, 0))

    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="project",
        entity_id=project.id,
        actor=user,
        changes={
            "shift_id": str(data.shift_id) if data.shift_id else None,
            "effective_from": start.isoformat(),
            "replaced": [
                {
                    "effective_from": s.effective_from.isoformat(),
                    "shift_id": str(s.shift_id) if s.shift_id else None,
                }
                for s in replaced
            ],
        },
        summary=(
            f"{project.name} works shift {shift.code} from {start}"
            if shift is not None
            else f"{project.name} follows the company's work week from {start}"
        ),
        request=request,
    )
    await session.commit()
    counts = await project_headcounts(session, user)
    return _project_shift_read(project, kept, counts.get(project.id, 0))


# ── Rosters ─────────────────────────────────────────────────────────────────


async def list_rosters(session: AsyncSession, user: User) -> list[Roster]:
    stmt = tenant_scoped(select(Roster).order_by(Roster.name), Roster, user)
    return list((await session.scalars(stmt)).all())


async def _roster(session: AsyncSession, user: User, roster_id: uuid.UUID) -> Roster:
    row = await session.scalar(
        tenant_scoped(select(Roster).where(Roster.id == roster_id), Roster, user)
    )
    if row is None:
        raise _not_found("Roster")
    return row


async def _check_roster_shifts(
    session: AsyncSession, user: User, data: RosterCreate | RosterUpdate
) -> None:
    wanted = {d.shift_id for d in data.days if d.shift_id is not None}
    if not wanted:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "A rotation with every day off has nobody working. "
                "Assign a shift to at least one day."
            ),
        )
    found = set(
        (
            await session.scalars(
                tenant_scoped(select(Shift.id).where(Shift.id.in_(wanted)), Shift, user)
            )
        ).all()
    )
    if wanted - found:
        raise _not_found("Shift")


async def create_roster(
    session: AsyncSession, user: User, data: RosterCreate, request: Request | None = None
) -> Roster:
    duplicate = await session.scalar(
        tenant_scoped(select(Roster.id).where(Roster.name == data.name), Roster, user)
    )
    if duplicate is not None:
        raise _conflict(f"A roster named {data.name} already exists")
    await _check_roster_shifts(session, user, data)

    roster = Roster(
        tenant_id=user.tenant_id,
        name=data.name,
        description=data.description,
        cycle_days=data.cycle_days,
        active=True,
    )
    session.add(roster)
    await session.flush()
    for day in data.days:
        session.add(
            RosterDay(
                tenant_id=user.tenant_id,
                roster_id=roster.id,
                day_index=day.day_index,
                shift_id=day.shift_id,
            )
        )
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="roster",
        entity_id=roster.id,
        actor=user,
        changes={
            "cycle_days": data.cycle_days,
            "days": [
                {"day_index": d.day_index, "shift_id": str(d.shift_id) if d.shift_id else None}
                for d in data.days
            ],
        },
        summary=f"Created roster {data.name} ({data.cycle_days}-day rotation)",
        request=request,
    )
    await session.commit()
    await session.refresh(roster, attribute_names=["days"])
    return roster


async def update_roster(
    session: AsyncSession,
    user: User,
    roster_id: uuid.UUID,
    data: RosterUpdate,
    request: Request | None = None,
) -> Roster:
    roster = await _roster(session, user, roster_id)
    duplicate = await session.scalar(
        tenant_scoped(
            select(Roster.id).where(Roster.name == data.name, Roster.id != roster.id),
            Roster,
            user,
        )
    )
    if duplicate is not None:
        raise _conflict(f"A roster named {data.name} already exists")
    await _check_roster_shifts(session, user, data)

    before = {
        "name": roster.name,
        "cycle_days": roster.cycle_days,
        "active": roster.active,
        "days": [
            {"day_index": d.day_index, "shift_id": str(d.shift_id) if d.shift_id else None}
            for d in sorted(roster.days, key=lambda d: d.day_index)
        ],
    }

    # Old days go first and are flushed, so the unique (roster, day_index)
    # constraint never sees the old and new row for the same position together.
    for day in list(roster.days):
        await session.delete(day)
    await session.flush()

    roster.name = data.name
    roster.description = data.description
    roster.cycle_days = data.cycle_days
    roster.active = data.active
    for day in data.days:
        session.add(
            RosterDay(
                tenant_id=user.tenant_id,
                roster_id=roster.id,
                day_index=day.day_index,
                shift_id=day.shift_id,
            )
        )

    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="roster",
        entity_id=roster.id,
        actor=user,
        changes={
            "before": before,
            "after": {
                "name": data.name,
                "cycle_days": data.cycle_days,
                "active": data.active,
                "days": [
                    {"day_index": d.day_index, "shift_id": str(d.shift_id) if d.shift_id else None}
                    for d in data.days
                ],
            },
        },
        summary=f"Updated roster {data.name}",
        request=request,
    )
    await session.commit()
    await session.refresh(roster, attribute_names=["days"])
    return roster


# ── Assignments ─────────────────────────────────────────────────────────────


async def _employee(session: AsyncSession, user: User, employee_id: uuid.UUID) -> Employee:
    row = await session.scalar(
        tenant_scoped(
            select(Employee).where(Employee.id == employee_id, Employee.deleted_at.is_(None)),
            Employee,
            user,
        )
    )
    if row is None:
        raise _not_found("Employee")
    return row


async def _close_open_assignments(
    session: AsyncSession,
    user: User,
    model: type[ShiftAssignment] | type[RosterAssignment],
    employee_id: uuid.UUID,
    effective_from,
) -> list[dict[str, str]]:
    rows = (
        await session.scalars(
            tenant_scoped(
                select(model).where(
                    model.employee_id == employee_id,
                    or_(model.effective_to.is_(None), model.effective_to >= effective_from),
                ),
                model,
                user,
            )
        )
    ).all()
    closed: list[dict[str, str]] = []
    for row in rows:
        if row.effective_from >= effective_from:
            raise _conflict(
                f"An assignment already starts on {row.effective_from}. End or replace "
                "that one first — two assignments on one day cannot be computed."
            )
        row.effective_to = effective_from - timedelta(days=1)
        closed.append({"id": str(row.id), "effective_to": row.effective_to.isoformat()})
    return closed


def _assignment_read(
    row: ShiftAssignment | RosterAssignment, employee: Employee, target_name: str
) -> AssignmentRead:
    is_shift = isinstance(row, ShiftAssignment)
    return AssignmentRead(
        id=row.id,
        kind="shift" if is_shift else "roster",
        employee_id=employee.id,
        employee_code=employee.employee_code,
        employee_name=employee.full_name,
        shift_id=row.shift_id if is_shift else None,
        roster_id=None if is_shift else row.roster_id,
        target_name=target_name,
        cycle_start_date=None if is_shift else row.cycle_start_date,
        effective_from=row.effective_from,
        effective_to=row.effective_to,
    )


async def list_assignments(
    session: AsyncSession, user: User, *, employee_id: uuid.UUID | None = None
) -> list[AssignmentRead]:
    shift_stmt = (
        select(ShiftAssignment, Employee, Shift)
        .join(Employee, Employee.id == ShiftAssignment.employee_id)
        .join(Shift, Shift.id == ShiftAssignment.shift_id)
    )
    roster_stmt = (
        select(RosterAssignment, Employee, Roster)
        .join(Employee, Employee.id == RosterAssignment.employee_id)
        .join(Roster, Roster.id == RosterAssignment.roster_id)
    )
    if employee_id is not None:
        shift_stmt = shift_stmt.where(ShiftAssignment.employee_id == employee_id)
        roster_stmt = roster_stmt.where(RosterAssignment.employee_id == employee_id)

    out: list[AssignmentRead] = []
    for row, employee, shift in (
        await session.execute(tenant_scoped(shift_stmt, ShiftAssignment, user))
    ).all():
        out.append(_assignment_read(row, employee, f"{shift.code} · {shift.name}"))
    for row, employee, roster in (
        await session.execute(tenant_scoped(roster_stmt, RosterAssignment, user))
    ).all():
        out.append(_assignment_read(row, employee, roster.name))

    out.sort(key=lambda a: (a.employee_code, -a.effective_from.toordinal(), a.kind))
    return out


async def assign_shift(
    session: AsyncSession,
    user: User,
    data: ShiftAssignmentCreate,
    request: Request | None = None,
) -> AssignmentRead:
    employee = await _employee(session, user, data.employee_id)
    shift = await _shift(session, user, data.shift_id)
    if not shift.active:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Shift {shift.code} is inactive. Reactivate it before assigning it.",
        )
    await qualifications.require_qualified(
        session, user, employee.id, [shift], data.effective_from, who=employee.employee_code
    )
    closed = await _close_open_assignments(
        session, user, ShiftAssignment, employee.id, data.effective_from
    )
    row = ShiftAssignment(
        tenant_id=user.tenant_id,
        employee_id=employee.id,
        shift_id=shift.id,
        effective_from=data.effective_from,
        effective_to=data.effective_to,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="shift_assignment",
        entity_id=row.id,
        actor=user,
        changes={
            "employee_id": str(employee.id),
            "shift_id": str(shift.id),
            "effective_from": data.effective_from.isoformat(),
            "effective_to": data.effective_to.isoformat() if data.effective_to else None,
            "closed": closed,
        },
        summary=(
            f"Assigned {employee.employee_code} to shift {shift.code} from {data.effective_from}"
        ),
        request=request,
    )
    await session.commit()
    await session.refresh(row)
    return _assignment_read(row, employee, f"{shift.code} · {shift.name}")


async def assign_roster(
    session: AsyncSession,
    user: User,
    data: RosterAssignmentCreate,
    request: Request | None = None,
) -> AssignmentRead:
    employee = await _employee(session, user, data.employee_id)
    roster = await _roster(session, user, data.roster_id)
    if not roster.active:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Roster {roster.name} is inactive. Reactivate it before assigning it.",
        )
    await qualifications.require_qualified(
        session,
        user,
        employee.id,
        [day.shift for day in roster.days if day.shift is not None],
        data.effective_from,
        who=employee.employee_code,
    )
    closed = await _close_open_assignments(
        session, user, RosterAssignment, employee.id, data.effective_from
    )
    row = RosterAssignment(
        tenant_id=user.tenant_id,
        employee_id=employee.id,
        roster_id=roster.id,
        cycle_start_date=data.cycle_start_date,
        effective_from=data.effective_from,
        effective_to=data.effective_to,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="roster_assignment",
        entity_id=row.id,
        actor=user,
        changes={
            "employee_id": str(employee.id),
            "roster_id": str(roster.id),
            "cycle_start_date": data.cycle_start_date.isoformat(),
            "effective_from": data.effective_from.isoformat(),
            "effective_to": data.effective_to.isoformat() if data.effective_to else None,
            "closed": closed,
        },
        summary=(
            f"Assigned {employee.employee_code} to roster {roster.name} from {data.effective_from}"
        ),
        request=request,
    )
    await session.commit()
    await session.refresh(row)
    return _assignment_read(row, employee, roster.name)


async def end_assignment(
    session: AsyncSession,
    user: User,
    *,
    kind: Literal["shift", "roster"],
    assignment_id: uuid.UUID,
    effective_to,
    request: Request | None = None,
) -> AssignmentRead:
    model = ShiftAssignment if kind == "shift" else RosterAssignment
    row = await session.scalar(
        tenant_scoped(select(model).where(model.id == assignment_id), model, user)
    )
    if row is None:
        raise _not_found("Assignment")
    if effective_to < row.effective_from:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"This assignment starts on {row.effective_from}; it cannot end before that.",
        )
    previous = row.effective_to
    row.effective_to = effective_to
    employee = await _employee(session, user, row.employee_id)
    if isinstance(row, ShiftAssignment):
        target = await _shift(session, user, row.shift_id)
        target_name = f"{target.code} · {target.name}"
    else:
        target_name = (await _roster(session, user, row.roster_id)).name

    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type=f"{kind}_assignment",
        entity_id=row.id,
        actor=user,
        changes={
            "effective_to": {
                "before": previous.isoformat() if previous else None,
                "after": effective_to.isoformat(),
            }
        },
        summary=f"Ended {employee.employee_code}'s {kind} assignment on {effective_to}",
        request=request,
    )
    await session.commit()
    await session.refresh(row)
    return _assignment_read(row, employee, target_name)


# ── People who do not punch ─────────────────────────────────────────────────
#
# A director or an admin who never punches would otherwise be absent every
# working day: emailed the absent report, asked to regularise, and docked pay.
# Listing them here makes a working day present without a punch. Each change
# recomputes the open days it touches straight away, in the same transaction
# as its audit row, so yesterday's "absent" goes before tomorrow's email.
# Locked days never move: a start or end inside a locked period is refused.


def _exemption_read(row: PunchExemption, employee: Employee) -> PunchExemptionRead:
    return PunchExemptionRead(
        id=row.id,
        employee_id=employee.id,
        employee_code=employee.employee_code,
        employee_name=employee.full_name,
        designation=employee.designation,
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        reason=row.reason,
    )


async def _last_locked_day(session: AsyncSession, user: User) -> date | None:
    return await session.scalar(
        tenant_scoped(
            select(func.max(AttendancePeriodLock.period_end)).where(
                AttendancePeriodLock.unlocked_at.is_(None)
            ),
            AttendancePeriodLock,
            user,
        )
    )


async def list_punch_exemptions(session: AsyncSession, user: User) -> PunchExemptionList:
    from app.services.attendance.service import local_today

    today = await local_today(session, user)
    last_locked = await _last_locked_day(session, user)
    first_open = last_locked + timedelta(days=1) if last_locked else None
    # The absent report covers last month while it is open, and this month.
    last_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    suggested = max(first_open, last_month) if first_open else last_month

    rows = (
        await session.execute(
            tenant_scoped(
                select(PunchExemption, Employee)
                .join(Employee, Employee.id == PunchExemption.employee_id)
                .where(Employee.deleted_at.is_(None))
                .order_by(Employee.first_name, PunchExemption.effective_from.desc()),
                PunchExemption,
                user,
            )
        )
    ).all()
    return PunchExemptionList(
        today=today,
        first_open_day=first_open,
        suggested_from=suggested,
        rows=[_exemption_read(row, employee) for row, employee in rows],
    )


async def _require_not_own(session: AsyncSession, user: User, employee: Employee) -> None:
    """Nobody with a manager decides their own attendance rule (as for corrections)."""
    from app.services.attendance.service import applies_directly

    if not await applies_directly(session, user, employee.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "You have a manager, so another admin sets whether you punch: nobody "
                "decides their own attendance."
            ),
        )


async def _recompute_open(
    session: AsyncSession,
    user: User,
    employee_id: uuid.UUID,
    start: date,
    end: date | None,
    request: Request | None,
) -> int:
    """Recompute this person's days from `start` to `end` (or yesterday), if any are over."""
    from app.services.attendance.service import local_today, recompute_range

    yesterday = await local_today(session, user) - timedelta(days=1)
    last = min(end, yesterday) if end is not None else yesterday
    if last < start:
        return 0
    return await recompute_range(
        session,
        user,
        employee_ids=[employee_id],
        start=start,
        end=last,
        skip_locked=True,
        request=request,
        commit=False,
    )


async def add_punch_exemption(
    session: AsyncSession,
    user: User,
    data: PunchExemptionCreate,
    request: Request | None = None,
) -> PunchExemptionRead:
    from app.services.attendance.service import require_open_from

    employee = await _employee(session, user, data.employee_id)
    await _require_not_own(session, user, employee)
    await require_open_from(session, user, data.effective_from)
    overlapping = await session.scalar(
        tenant_scoped(
            select(PunchExemption).where(
                PunchExemption.employee_id == employee.id,
                or_(
                    PunchExemption.effective_to.is_(None),
                    PunchExemption.effective_to >= data.effective_from,
                ),
                *(
                    [PunchExemption.effective_from <= data.effective_to]
                    if data.effective_to is not None
                    else []
                ),
            ),
            PunchExemption,
            user,
        )
    )
    if overlapping is not None:
        until = (
            f"to {overlapping.effective_to:%d %b %Y}"
            if overlapping.effective_to
            else "with no end date"
        )
        raise _conflict(
            f"{employee.full_name} is already listed from "
            f"{overlapping.effective_from:%d %b %Y} {until}. End that one first, or "
            "choose dates that do not overlap it."
        )

    row = PunchExemption(
        tenant_id=user.tenant_id,
        employee_id=employee.id,
        effective_from=data.effective_from,
        effective_to=data.effective_to,
        reason=data.reason,
        created_by_user_id=user.id,
    )
    session.add(row)
    await session.flush()
    days = await _recompute_open(
        session, user, employee.id, data.effective_from, data.effective_to, request
    )
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="punch_exemption",
        entity_id=row.id,
        actor=user,
        changes={
            "employee_id": str(employee.id),
            "effective_from": data.effective_from.isoformat(),
            "effective_to": data.effective_to.isoformat() if data.effective_to else None,
            "reason": data.reason,
            "days_recomputed": days,
        },
        summary=(
            f"{employee.employee_code} no longer has to punch in and out, "
            f"from {data.effective_from}"
        ),
        request=request,
    )
    await session.commit()
    await session.refresh(row)
    return _exemption_read(row, employee)


async def _exemption(session: AsyncSession, user: User, exemption_id: uuid.UUID) -> PunchExemption:
    row = await session.scalar(
        tenant_scoped(
            select(PunchExemption).where(PunchExemption.id == exemption_id), PunchExemption, user
        )
    )
    if row is None:
        raise _not_found("Entry")
    return row


async def end_punch_exemption(
    session: AsyncSession,
    user: User,
    exemption_id: uuid.UUID,
    data: PunchExemptionEnd,
    request: Request | None = None,
) -> PunchExemptionRead:
    """From the day after `effective_to`, the person punches like anyone again."""
    from app.services.attendance.service import require_open_from

    row = await _exemption(session, user, exemption_id)
    employee = await _employee(session, user, row.employee_id)
    await _require_not_own(session, user, employee)
    if data.effective_to < row.effective_from:
        raise _unprocessable(
            f"This started on {row.effective_from:%d %b %Y}; the last day cannot be before "
            "that. To undo it altogether, delete it."
        )
    if row.effective_to is not None and data.effective_to >= row.effective_to:
        raise _unprocessable(
            f"It already ends on {row.effective_to:%d %b %Y}. Choose an earlier last day."
        )
    back_from = data.effective_to + timedelta(days=1)
    await require_open_from(session, user, back_from)
    previous = row.effective_to
    row.effective_to = data.effective_to
    await session.flush()
    days = await _recompute_open(session, user, employee.id, back_from, previous, request)
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="punch_exemption",
        entity_id=row.id,
        actor=user,
        changes={
            "effective_to": {
                "before": previous.isoformat() if previous else None,
                "after": data.effective_to.isoformat(),
            },
            "days_recomputed": days,
        },
        summary=f"{employee.employee_code} punches in and out again from {back_from}",
        request=request,
    )
    await session.commit()
    await session.refresh(row)
    return _exemption_read(row, employee)


async def delete_punch_exemption(
    session: AsyncSession,
    user: User,
    exemption_id: uuid.UUID,
    request: Request | None = None,
) -> None:
    """Undo an entry made by mistake: its days are judged from punches again.

    Only while none of its days is locked; once a month it covers is paid,
    end it instead.
    """
    from app.services.attendance.service import require_open_from

    row = await _exemption(session, user, exemption_id)
    employee = await _employee(session, user, row.employee_id)
    await _require_not_own(session, user, employee)
    try:
        await require_open_from(session, user, row.effective_from)
    except HTTPException as locked:
        raise _conflict(
            f"{locked.detail} Some of its days are locked (paid), so it cannot be deleted; "
            "end it instead."
        ) from locked
    start, end = row.effective_from, row.effective_to
    snapshot = {
        "employee_id": str(employee.id),
        "effective_from": start.isoformat(),
        "effective_to": end.isoformat() if end else None,
        "reason": row.reason,
    }
    await session.delete(row)
    await session.flush()
    days = await _recompute_open(session, user, employee.id, start, end, request)
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.DELETE,
        entity_type="punch_exemption",
        entity_id=exemption_id,
        actor=user,
        changes={**snapshot, "days_recomputed": days},
        summary=f"Deleted {employee.employee_code}'s no-punch entry from {start}",
        request=request,
    )
    await session.commit()


# ── Work locations ──────────────────────────────────────────────────────────


async def list_work_locations(session: AsyncSession, user: User) -> list[WorkLocation]:
    stmt = tenant_scoped(select(WorkLocation).order_by(WorkLocation.name), WorkLocation, user)
    return list((await session.scalars(stmt)).all())


async def create_work_location(
    session: AsyncSession,
    user: User,
    data: WorkLocationCreate,
    request: Request | None = None,
) -> WorkLocation:
    if data.location_id is not None:
        exists = await session.scalar(
            tenant_scoped(
                select(Location.id).where(Location.id == data.location_id), Location, user
            )
        )
        if exists is None:
            raise _not_found("Location")

    row = WorkLocation(
        tenant_id=user.tenant_id,
        name=data.name,
        location_id=data.location_id,
        latitude=data.latitude,
        longitude=data.longitude,
        radius_metres=data.radius_metres,
        active=True,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="work_location",
        entity_id=row.id,
        actor=user,
        changes={"name": data.name, "radius_metres": data.radius_metres},
        summary=f"Added geofenced work location {data.name} ({data.radius_metres} m)",
        request=request,
    )
    await session.commit()
    await session.refresh(row)
    return row


# ── Workspace attendance settings ───────────────────────────────────────────


async def attendance_settings(session: AsyncSession, user: User) -> AttendanceSettings:
    """The workspace's attendance settings; "optional" location when never set."""
    tenant = await session.get(Tenant, user.tenant_id)
    raw = ((tenant.settings or {}).get("attendance") or {}) if tenant else {}
    return AttendanceSettings.model_validate(raw)


async def attendance_settings_with_locations(
    session: AsyncSession, user: User
) -> AttendanceSettingsRead:
    """The settings, plus the active work locations the punch map draws."""
    settings = await attendance_settings(session, user)
    stmt = select(WorkLocation).where(WorkLocation.active.is_(True)).order_by(WorkLocation.name)
    locations = (await session.scalars(tenant_scoped(stmt, WorkLocation, user))).all()
    return AttendanceSettingsRead(
        **settings.model_dump(),
        work_locations=[
            WorkLocationPin(
                name=row.name,
                latitude=float(row.latitude),
                longitude=float(row.longitude),
                radius_metres=row.radius_metres,
            )
            for row in locations
        ],
    )


async def update_attendance_settings(
    session: AsyncSession,
    user: User,
    data: AttendanceSettings,
    request: Request | None = None,
) -> AttendanceSettings:
    tenant = await session.get(Tenant, user.tenant_id)
    if tenant is None:
        raise _not_found("Workspace")
    from app.services.attendance import late_rule
    from app.services.attendance.service import local_today

    before = await attendance_settings(session, user)
    settings = dict(tenant.settings or {})
    sent = data.model_dump(mode="json", exclude_unset=True)
    # The rule's start month is the server's to set, never the caller's.
    sent.pop("late_marks_rule_from", None)
    for key in ("late_marks_per_half_day", "monthly_correction_limit"):
        if (
            key in sent
            and sent[key] != getattr(before, key)
            and user.role not in (UserRole.ADMIN, UserRole.SUPER_ADMIN)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Only an admin changes the late-mark rule and the monthly correction limit: "
                    "they decide half days and pay."
                ),
            )
    today = await local_today(session, user)
    month = today.replace(day=1)
    rule_changed = (
        "late_marks_per_half_day" in sent
        and sent["late_marks_per_half_day"] != before.late_marks_per_half_day
    )
    if rule_changed:
        sent["late_marks_rule_from"] = (
            month.isoformat() if sent["late_marks_per_half_day"] else None
        )
    # Only what was sent: saving the location rule must not reset the photo rule.
    settings["attendance"] = {**(settings.get("attendance") or {}), **sent}
    # Reassigned, not mutated: JSONB changes are only seen on assignment.
    tenant.settings = settings
    after = AttendanceSettings.model_validate(settings["attendance"])

    if rule_changed:
        # This month follows the new rule straight away; earlier months stay.
        last_day = (month + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        await late_rule.undo_late_rule(session, user, start=month, end=last_day)
        await late_rule.apply_late_rule(
            session,
            user,
            employee_ids=None,
            start=month,
            end=last_day,
            every=after.late_marks_per_half_day,
            rule_from=after.late_marks_rule_from,
        )

    def rule_words(every: int | None) -> str:
        return f"every {every} late marks a half day" if every else "late marks cost nothing"

    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="attendance_settings",
        entity_id=tenant.id,
        actor=user,
        changes={
            "before": before.model_dump(mode="json"),
            "after": after.model_dump(mode="json"),
        },
        summary=(
            f"Punch location is now {after.location_mode}, punch photo {after.photo_mode}; "
            f"{rule_words(after.late_marks_per_half_day)}; corrections per month: "
            f"{after.monthly_correction_limit or 'no limit'}; absent report emails "
            f"{'on' if after.absent_report_emails else 'off'}"
        ),
        request=request,
    )
    await session.commit()
    return after
