"""Attendance persistence: punches, recomputation, locks and the LOP feed.

The arithmetic lives in `computation.py`. This module is the database side —
fetching what a day needs, writing the derived result, and enforcing the two
rules payroll depends on:

- `AttendancePunch` is insert-only. There is no update or delete function here,
  by design.
- Payroll cannot run against an unlocked attendance period. Assuming zero LOP
  silently overpays, which is worse than blocking the run.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, Request, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions
from app.core.deps import tenant_scoped
from app.models.attendance import (
    AttendanceDay,
    AttendancePeriodLock,
    AttendancePunch,
    AttendanceRegularisation,
    AttendanceStatus,
    ProjectShift,
    PunchDirection,
    PunchExemption,
    PunchSource,
    RegularisationKind,
    RegularisationStatus,
    Roster,
    RosterAssignment,
    Shift,
    ShiftAssignment,
    WorkLocation,
    shift_off_on,
)
from app.models.audit import AuditAction
from app.models.employee import Employee, EmploymentStatus
from app.models.leave import LeaveRequest, LeaveRequestStatus, LeaveType
from app.models.notifications import Channel, DigestMode
from app.models.org import LegalEntity, Location
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.schemas.attendance import RegularisationOutcome
from app.services import audit
from app.services.approvals.email_actions import ApprovalRef
from app.services.attendance.computation import (
    ComputedDay,
    DayInputs,
    PunchRecord,
    attendance_window,
    compute_day,
)
from app.services.leave.engine import is_marked_by_hr
from app.services.leave.holidays import holiday_records_for_employees, holidays_for_employees
from app.services.notifications.dispatch import notify, register_event

EARTH_RADIUS_METRES = 6_371_000


class AttendanceLockError(RuntimeError):
    """Attendance for the requested period is not finalised, or is locked."""


# ── Geofencing ──────────────────────────────────────────────────────────────


def haversine_metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two points.

    Accurate enough for a geofence of a few hundred metres, and cheap — this
    runs on every mobile punch.
    """
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * EARTH_RADIUS_METRES * math.asin(math.sqrt(a))


async def _evaluate_geofence(
    session: AsyncSession, user: User, latitude: float | None, longitude: float | None
) -> tuple[bool, int | None, str | None]:
    """Return `(outside_geofence, metres_beyond_nearest_edge, nearest_location_name)`.

    The distance is measured to the nearest location's edge, so it is negative
    inside a geofence.

    A punch with no coordinates is not "outside" — it simply was not geofenced,
    which is the normal case for a biometric device.
    """
    if latitude is None or longitude is None:
        return False, None, None

    stmt = tenant_scoped(
        select(WorkLocation).where(WorkLocation.active.is_(True)), WorkLocation, user
    )
    locations = (await session.scalars(stmt)).all()
    if not locations:
        # No geofences configured means nothing to be outside of.
        return False, None, None

    nearest = min(
        locations,
        key=lambda loc: haversine_metres(
            latitude, longitude, float(loc.latitude), float(loc.longitude)
        )
        - loc.radius_metres,
    )
    beyond = (
        haversine_metres(latitude, longitude, float(nearest.latitude), float(nearest.longitude))
        - nearest.radius_metres
    )
    return beyond > 0, int(round(beyond)), nearest.name


# ── Punches ─────────────────────────────────────────────────────────────────


async def record_punch(
    session: AsyncSession,
    user: User,
    *,
    employee_id: uuid.UUID,
    punched_at: datetime,
    direction: PunchDirection,
    source: PunchSource,
    device_id: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    raw_payload: dict | None = None,
    photo_key: str | None = None,
    request: Request | None = None,
    commit: bool = True,
) -> AttendancePunch:
    """Store one punch.

    A punch outside every geofence is stored and flagged, never rejected. An
    employee who cannot punch stops trying, and then there is no data at all —
    which is a worse outcome than a flagged punch HR can judge.
    """
    outside, distance, label = await _evaluate_geofence(session, user, latitude, longitude)

    punch = AttendancePunch(
        tenant_id=user.tenant_id,
        employee_id=employee_id,
        punched_at=punched_at,
        direction=direction,
        source=source,
        device_id=device_id,
        latitude=latitude,
        longitude=longitude,
        outside_geofence=outside,
        nearest_location_metres=distance,
        location_label=label,
        raw_payload=raw_payload or {},
        photo_key=photo_key,
    )
    session.add(punch)
    await session.flush()

    if commit:
        await session.commit()
        await session.refresh(punch)
    return punch


# ── Inputs for a day ────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ShiftPlan:
    """What an employee is scheduled to work on one date, and why."""

    shift: Shift | None
    # A roster rotation day with no shift: a week off.
    roster_week_off: bool = False
    # Nothing was assigned to the person; their project's, their legal
    # entity's or the workspace's shift applies.
    from_default: bool = False

    def is_off(self, day: date) -> bool:
        """A weekly off: a rostered week off, or the shift's (alternate) weekly off."""
        return self.roster_week_off or (self.shift is not None and shift_off_on(self.shift, day))


class ShiftResolver:
    """Which shift is in force for each employee on each date, loaded in bulk.

    Resolution order: a direct shift assignment (the most specific statement
    of intent), then a roster rotation, then the shift of the employee's
    project on that date, then the work week of their legal entity, then the
    workspace's default shift. A handful of queries for
    any number of employees and days — resolving per employee-day is what made
    a month's recompute time out.
    """

    def __init__(
        self,
        assignments: dict[uuid.UUID, list[ShiftAssignment]],
        rosters: dict[uuid.UUID, list[RosterAssignment]],
        default_shift: Shift | None,
        entity_shifts: dict[uuid.UUID, Shift] | None = None,
        project_shifts: dict[uuid.UUID, list[ProjectShift]] | None = None,
    ) -> None:
        self._assignments = assignments
        self._rosters = rosters
        self.default_shift = default_shift
        # Employee id to their project's shifts, the latest start first.
        self._project_shifts = project_shifts or {}
        # Employee id to their legal entity's work week, where it has one.
        self._entity_shifts = entity_shifts or {}

    @classmethod
    async def load(
        cls,
        session: AsyncSession,
        user: User,
        employee_ids: list[uuid.UUID],
        start: date,
        end: date,
    ) -> ShiftResolver:
        assignments: dict[uuid.UUID, list[ShiftAssignment]] = {}
        rosters: dict[uuid.UUID, list[RosterAssignment]] = {}
        if employee_ids:
            for row in (
                await session.scalars(
                    tenant_scoped(
                        select(ShiftAssignment)
                        .where(
                            ShiftAssignment.employee_id.in_(employee_ids),
                            ShiftAssignment.effective_from <= end,
                            or_(
                                ShiftAssignment.effective_to.is_(None),
                                ShiftAssignment.effective_to >= start,
                            ),
                        )
                        .order_by(ShiftAssignment.effective_from.desc()),
                        ShiftAssignment,
                        user,
                    )
                )
            ).all():
                assignments.setdefault(row.employee_id, []).append(row)
            for row in (
                await session.scalars(
                    tenant_scoped(
                        select(RosterAssignment)
                        .where(
                            RosterAssignment.employee_id.in_(employee_ids),
                            RosterAssignment.effective_from <= end,
                            or_(
                                RosterAssignment.effective_to.is_(None),
                                RosterAssignment.effective_to >= start,
                            ),
                        )
                        .order_by(RosterAssignment.effective_from.desc()),
                        RosterAssignment,
                        user,
                    )
                )
            ).all():
                rosters.setdefault(row.employee_id, []).append(row)
        default_shift = await default_shift_for(session, user)
        entity_shifts = await _entity_shifts_for(session, user, employee_ids)
        project_shifts = await _project_shifts_for(session, user, employee_ids, end)
        return cls(assignments, rosters, default_shift, entity_shifts, project_shifts)

    def resolve(self, employee_id: uuid.UUID, on_date: date) -> ShiftPlan:
        for assignment in self._assignments.get(employee_id, []):
            if assignment.effective_from <= on_date and (
                assignment.effective_to is None or assignment.effective_to >= on_date
            ):
                return ShiftPlan(shift=assignment.shift)

        for roster_assignment in self._rosters.get(employee_id, []):
            if roster_assignment.effective_from <= on_date and (
                roster_assignment.effective_to is None or roster_assignment.effective_to >= on_date
            ):
                roster: Roster = roster_assignment.roster
                if roster.cycle_days <= 0:
                    break
                # Position in the rotation. Modulo handles dates before the anchor too.
                offset = (on_date - roster_assignment.cycle_start_date).days % roster.cycle_days
                day = next((d for d in roster.days if d.day_index == offset), None)
                if day is None:
                    break
                if day.shift is None:
                    return ShiftPlan(shift=None, roster_week_off=True)
                return ShiftPlan(shift=day.shift)

        for project_shift in self._project_shifts.get(employee_id, []):
            if project_shift.effective_from <= on_date:
                if project_shift.shift is not None:
                    return ShiftPlan(shift=project_shift.shift, from_default=True)
                break  # Back to the company's work week from that day.

        entity_shift = self._entity_shifts.get(employee_id)
        if entity_shift is not None:
            return ShiftPlan(shift=entity_shift, from_default=True)
        if self.default_shift is not None:
            return ShiftPlan(shift=self.default_shift, from_default=True)
        return ShiftPlan(shift=None)


async def punch_exemptions_for(
    session: AsyncSession, user: User, employee_ids: list[uuid.UUID], start: date, end: date
) -> dict[uuid.UUID, list[PunchExemption]]:
    """Each person's no-punch spans that touch `start`..`end`."""
    if not employee_ids:
        return {}
    found: dict[uuid.UUID, list[PunchExemption]] = {}
    for row in (
        await session.scalars(
            tenant_scoped(
                select(PunchExemption).where(
                    PunchExemption.employee_id.in_(employee_ids),
                    PunchExemption.effective_from <= end,
                    or_(
                        PunchExemption.effective_to.is_(None),
                        PunchExemption.effective_to >= start,
                    ),
                ),
                PunchExemption,
                user,
            )
        )
    ).all():
        found.setdefault(row.employee_id, []).append(row)
    return found


async def _project_shifts_for(
    session: AsyncSession, user: User, employee_ids: list[uuid.UUID], end: date
) -> dict[uuid.UUID, list[ProjectShift]]:
    """Each employee's project's shifts that start by `end`, the latest first."""
    if not employee_ids:
        return {}
    by_project: dict[uuid.UUID, list[ProjectShift]] = {}
    for row in (
        await session.scalars(
            tenant_scoped(
                select(ProjectShift)
                .where(ProjectShift.effective_from <= end)
                .order_by(ProjectShift.effective_from.desc()),
                ProjectShift,
                user,
            )
        )
    ).all():
        by_project.setdefault(row.project_id, []).append(row)
    if not by_project:
        return {}
    people = (
        await session.execute(
            tenant_scoped(
                select(Employee.id, Employee.project_id).where(
                    Employee.id.in_(employee_ids), Employee.project_id.in_(by_project)
                ),
                Employee,
                user,
            )
        )
    ).all()
    return {employee_id: by_project[project_id] for employee_id, project_id in people}


async def _entity_shifts_for(
    session: AsyncSession, user: User, employee_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Shift]:
    """Each employee's legal-entity work week, for those whose entity sets one."""
    if not employee_ids:
        return {}
    rows = (
        await session.execute(
            tenant_scoped(
                select(Employee.id, LegalEntity.default_shift_id)
                .join(LegalEntity, LegalEntity.id == Employee.legal_entity_id)
                .where(
                    Employee.id.in_(employee_ids),
                    LegalEntity.default_shift_id.is_not(None),
                ),
                Employee,
                user,
            )
        )
    ).all()
    if not rows:
        return {}
    shifts = {
        shift.id: shift
        for shift in (
            await session.scalars(
                tenant_scoped(
                    select(Shift).where(
                        Shift.id.in_({shift_id for _, shift_id in rows}),
                        Shift.active.is_(True),
                    ),
                    Shift,
                    user,
                )
            )
        ).all()
    }
    return {employee_id: shifts[shift_id] for employee_id, shift_id in rows if shift_id in shifts}


async def default_shift_for(session: AsyncSession, user: User) -> Shift | None:
    """The workspace's general shift, if HR has marked one."""
    return await session.scalar(
        tenant_scoped(
            select(Shift).where(Shift.is_default.is_(True), Shift.active.is_(True)),
            Shift,
            user,
        )
    )


async def resolve_shift_plan(
    session: AsyncSession, user: User, employee_id: uuid.UUID, on_date: date
) -> ShiftPlan:
    resolver = await ShiftResolver.load(session, user, [employee_id], on_date, on_date)
    return resolver.resolve(employee_id, on_date)


@dataclass(frozen=True, slots=True)
class UnpaidLeaveSpan:
    """An approved full-day unpaid request, for finding sandwiched off days."""

    start: date
    end: date
    total_days: Decimal


async def _leave_days_for(
    session: AsyncSession, user: User, employee_id: uuid.UUID, start: date, end: date
) -> tuple[
    dict[date, tuple[bool, bool]],
    list[UnpaidLeaveSpan],
    dict[date, AttendanceStatus],
    dict[date, datetime],
]:
    """Approved leave by date → `(is_half_day, is_paid)`, the unpaid spans, the
    dates an approved Holiday or Week off request marks as such, and when HR
    last marked leave on each date itself (`leave.service.mark`).

    Two half days on one date (a first half and a second half) are one full
    day: on leave if both halves are paid, loss of pay if neither is, and a
    half-payable day when only one is.
    """
    stmt = tenant_scoped(
        select(LeaveRequest, LeaveType)
        .join(LeaveType, LeaveType.id == LeaveRequest.leave_type_id)
        .where(
            LeaveRequest.employee_id == employee_id,
            LeaveRequest.status == LeaveRequestStatus.APPROVED,
            LeaveRequest.start_date <= end,
            LeaveRequest.end_date >= start,
        ),
        LeaveRequest,
        user,
    )
    result: dict[date, tuple[bool, bool]] = {}
    unpaid: list[UnpaidLeaveSpan] = []
    marked: dict[date, AttendanceStatus] = {}
    hr_marked: dict[date, datetime] = {}
    for leave, leave_type in (await session.execute(stmt)).all():
        if leave.decided_at is not None and is_marked_by_hr(leave.approval_chain):
            cursor = max(leave.start_date, start)
            while cursor <= min(leave.end_date, end):
                if cursor not in hr_marked or hr_marked[cursor] < leave.decided_at:
                    hr_marked[cursor] = leave.decided_at
                cursor += timedelta(days=1)
        if leave_type.marks_day_as is not None:
            status = (
                AttendanceStatus.HOLIDAY
                if leave_type.marks_day_as == "holiday"
                else AttendanceStatus.WEEK_OFF
            )
            cursor = max(leave.start_date, start)
            while cursor <= min(leave.end_date, end):
                marked[cursor] = status
                result.setdefault(cursor, (False, True))
                cursor += timedelta(days=1)
            continue
        if not leave_type.is_paid and not leave.is_half_day:
            unpaid.append(
                UnpaidLeaveSpan(
                    start=leave.start_date,
                    end=leave.end_date,
                    total_days=Decimal(str(leave.total_days)),
                )
            )
        cursor = max(leave.start_date, start)
        last = min(leave.end_date, end)
        while cursor <= last:
            entry = (leave.is_half_day, leave_type.is_paid)
            earlier = result.get(cursor)
            if earlier is not None and earlier[0] and entry[0]:
                both_paid = earlier[1] and entry[1]
                either_paid = earlier[1] or entry[1]
                # Full day paid, full day unpaid, or one paid half: half-payable.
                if both_paid:
                    entry = (False, True)
                elif either_paid:
                    entry = (True, False)
                else:
                    entry = (False, False)
            result[cursor] = entry
            cursor += timedelta(days=1)
    return result, unpaid, marked, hr_marked


def _sandwiched_unpaid_days(spans: list[UnpaidLeaveSpan], is_off: Any) -> set[date]:
    """Offs strictly between the first and last working day of unpaid leave that charged them.

    The leave engine charges them under a policy's sandwich rule; a request
    charged more days than it has working days is one where that happened.
    """
    found: set[date] = set()
    for span in spans:
        working: list[date] = []
        offs: list[date] = []
        cursor = span.start
        while cursor <= span.end:
            (offs if is_off(cursor) else working).append(cursor)
            cursor += timedelta(days=1)
        if len(working) >= 2 and span.total_days > len(working):
            found |= {d for d in offs if working[0] < d < working[-1]}
    return found


async def _regularisations_for(
    session: AsyncSession, user: User, employee_id: uuid.UUID, start: date, end: date
) -> dict[date, AttendanceRegularisation]:
    """The approved regularisation per date; the most recently decided one wins."""
    stmt = tenant_scoped(
        select(AttendanceRegularisation)
        .where(
            AttendanceRegularisation.employee_id == employee_id,
            AttendanceRegularisation.status == RegularisationStatus.APPROVED,
            AttendanceRegularisation.attendance_date >= start,
            AttendanceRegularisation.attendance_date <= end,
        )
        .order_by(AttendanceRegularisation.decided_at.asc().nulls_first()),
        AttendanceRegularisation,
        user,
    )
    return {r.attendance_date: r for r in (await session.scalars(stmt)).all()}


async def _locked_dates(session: AsyncSession, user: User, start: date, end: date) -> set[date]:
    """Dates inside any active lock that overlaps the range."""
    locks = (
        await session.scalars(
            tenant_scoped(
                select(AttendancePeriodLock).where(
                    AttendancePeriodLock.unlocked_at.is_(None),
                    AttendancePeriodLock.period_start <= end,
                    AttendancePeriodLock.period_end >= start,
                ),
                AttendancePeriodLock,
                user,
            )
        )
    ).all()
    locked: set[date] = set()
    for lock in locks:
        cursor = max(lock.period_start, start)
        while cursor <= min(lock.period_end, end):
            locked.add(cursor)
            cursor += timedelta(days=1)
    return locked


# ── Recomputation ───────────────────────────────────────────────────────────


async def recompute_range(
    session: AsyncSession,
    user: User,
    *,
    employee_ids: list[uuid.UUID] | None,
    start: date,
    end: date,
    force: bool = False,
    skip_locked: bool = False,
    missing_only: bool = False,
    request: Request | None = None,
    commit: bool = True,
) -> int:
    """Recompute `AttendanceDay` for a date range.

    Idempotent: the computation is a pure function of punches, leave, holidays,
    regularisations and shift, so running it twice writes identical values.

    Only days that are over are written. A day whose attendance window is still
    open (today, or last night's shift still running) is left alone: judging it
    now would record a missed punch-out for somebody who simply has not left
    yet. Each person's range is also clipped to their employment — nobody is
    absent before they joined or after they left.

    A locked period is refused unless `force` (which only an explicit unlock
    sets); with `skip_locked` its days are skipped instead, for the nightly job.
    `missing_only` computes only days that have no row yet, or that were
    judged without any shift (backfill) — once a shift applies they can be judged.
    `commit=False` leaves the transaction open for a caller that writes its own
    change (a regularisation decision, a leave approval) in the same commit.
    """
    if end < start:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="End date cannot be before start date",
        )

    locked: set[date] = set()
    if not force:
        if skip_locked:
            locked = await _locked_dates(session, user, start, end)
        else:
            lock = await _any_lock_overlapping(session, user, start, end)
            if lock is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Attendance for {lock.period_start} to {lock.period_end} is locked. "
                        "Unlock the period first — the unlock is audited."
                    ),
                )

    people_stmt = select(Employee.id, Employee.date_of_joining, Employee.date_of_exit).where(
        Employee.deleted_at.is_(None),
        Employee.status != EmploymentStatus.PRE_JOINING,
    )
    if employee_ids is not None:
        people_stmt = people_stmt.where(Employee.id.in_(employee_ids))
    people = (await session.execute(tenant_scoped(people_stmt, Employee, user))).all()
    ids = [row[0] for row in people]

    holidays = await holiday_records_for_employees(session, user, ids, start, end)
    zones = await employee_timezones(session, user, ids)
    resolver = await ShiftResolver.load(session, user, ids, start, end)
    no_punch = await punch_exemptions_for(session, user, ids, start, end)
    now = datetime.now(UTC)
    written = 0

    for employee_id, joined, left in people:
        first = max(start, joined) if joined else start
        last = min(end, left) if left else end
        if last < first:
            continue
        zone = zones.get(employee_id, UTC)

        leave, unpaid_spans, marked_off, hr_marked_leave = await _leave_days_for(
            session, user, employee_id, first, last
        )
        regularisations = await _regularisations_for(session, user, employee_id, first, last)
        # A correction or a manual mark beats leave on the same day: leave a
        # manager approves after HR marked the day leaves HR's mark standing.
        # Leave HR marks itself is HR's newer decision, so it replaces a mark
        # or correction from before it (and a later one replaces the leave).
        for day, leave_at in hr_marked_leave.items():
            earlier = regularisations.get(day)
            if earlier is not None and earlier.decided_at and earlier.decided_at < leave_at:
                del regularisations[day]
        employee_holidays = holidays.get(employee_id, {})

        def is_off(day: date, employee_id: uuid.UUID = employee_id) -> bool:
            return resolver.resolve(employee_id, day).is_off(day) or day in holidays.get(
                employee_id, {}
            )

        sandwiched = _sandwiched_unpaid_days(unpaid_spans, is_off)

        # Punches are fetched once for the whole range, widened by a day on
        # each side so a night shift's post-midnight OUT is available.
        punch_stmt = tenant_scoped(
            select(AttendancePunch)
            .where(
                AttendancePunch.employee_id == employee_id,
                AttendancePunch.punched_at
                >= datetime.combine(first - timedelta(days=1), datetime.min.time(), tzinfo=UTC),
                AttendancePunch.punched_at
                <= datetime.combine(last + timedelta(days=2), datetime.min.time(), tzinfo=UTC),
            )
            .order_by(AttendancePunch.punched_at),
            AttendancePunch,
            user,
        )
        all_punches = list((await session.scalars(punch_stmt)).all())

        existing_stmt = tenant_scoped(
            select(AttendanceDay).where(
                AttendanceDay.employee_id == employee_id,
                AttendanceDay.attendance_date >= first,
                AttendanceDay.attendance_date <= last,
            ),
            AttendanceDay,
            user,
        )
        existing = {d.attendance_date: d for d in (await session.scalars(existing_stmt)).all()}

        cursor = first
        while cursor <= last:
            day = cursor
            cursor += timedelta(days=1)
            if day in locked or (missing_only and day in existing and not _unjudged(existing[day])):
                continue

            plan = resolver.resolve(employee_id, day)
            shift = plan.shift
            if missing_only and day in existing and shift is None and not plan.roster_week_off:
                # Still no shift for it: judging it again would change nothing.
                continue
            if shift is not None:
                window_start, window_end = attendance_window(shift, day, zone)
            else:
                window_start = datetime.combine(day, datetime.min.time(), tzinfo=zone)
                window_end = window_start + timedelta(days=1)
            regularisation = regularisations.get(day)
            if window_end > now and regularisation is None:
                # Still in progress (or ahead); the nightly job computes it once
                # it is over. A row left from earlier inputs — leave since
                # cancelled, say — is derived data and goes.
                stale = existing.get(day)
                if stale is not None:
                    await session.delete(stale)
                continue

            day_punches = [
                PunchRecord(punched_at=p.punched_at, direction=p.direction)
                for p in all_punches
                if window_start <= p.punched_at <= window_end
            ]
            leave_entry = leave.get(day)
            holiday = employee_holidays.get(day)
            computed = compute_day(
                DayInputs(
                    employee_id=employee_id,
                    attendance_date=day,
                    shift=shift,
                    punches=day_punches,
                    is_holiday=holiday is not None,
                    holiday_name=holiday.name if holiday is not None else None,
                    holiday_is_paid=holiday.is_paid if holiday is not None else True,
                    on_approved_leave=leave_entry is not None,
                    leave_is_half_day=leave_entry[0] if leave_entry else False,
                    leave_is_paid=leave_entry[1] if leave_entry else True,
                    # Overlapping requests are refused, so a marked date has
                    # no leave of its own.
                    leave_marks_day_as=marked_off.get(day),
                    regularised_status=(
                        regularisation.requested_status if regularisation else None
                    ),
                    regularised_kind=regularisation.kind if regularisation else None,
                    regularised_directly=(
                        regularisation.applied_directly if regularisation else False
                    ),
                    regularised_first_in=(
                        regularisation.requested_first_in if regularisation else None
                    ),
                    regularised_last_out=(
                        regularisation.requested_last_out if regularisation else None
                    ),
                    roster_week_off=plan.roster_week_off,
                    sandwiched_unpaid_leave=day in sandwiched,
                    punch_not_required=any(
                        span.covers(day) for span in no_punch.get(employee_id, ())
                    ),
                    timezone=zone,
                )
            )

            _upsert_day(session, user, employee_id, shift, computed, existing.get(day))
            written += 1

    if written:
        # Every Nth late mark in a month is a half day: re-counted over each
        # month touched, so the half day follows the late marks as they now stand.
        from app.services.attendance import late_rule, setup

        rules = await setup.attendance_settings(session, user)
        await late_rule.apply_late_rule(
            session,
            user,
            employee_ids=ids if employee_ids is not None else None,
            start=start,
            end=end,
            every=rules.late_marks_per_half_day,
            rule_from=rules.late_marks_rule_from,
        )

    if written or not missing_only:
        # A backfill that found nothing to fill is not an event worth a row.
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            action=AuditAction.UPDATE,
            entity_type="attendance_day",
            actor=user,
            summary=(
                f"Recomputed attendance for {len(ids)} employee(s), "
                f"{start} to {end} ({written} days)"
            ),
            request=request,
        )
    if commit:
        await session.commit()
    return written


async def _any_lock_overlapping(
    session: AsyncSession, user: User, start: date, end: date
) -> AttendancePeriodLock | None:
    return await session.scalar(
        tenant_scoped(
            select(AttendancePeriodLock).where(
                AttendancePeriodLock.unlocked_at.is_(None),
                AttendancePeriodLock.period_start <= end,
                AttendancePeriodLock.period_end >= start,
            ),
            AttendancePeriodLock,
            user,
        )
    )


async def require_open_from(session: AsyncSession, user: User, start: date) -> None:
    """Refuse a change that takes effect on `start` and reaches a locked day."""
    last_locked = await session.scalar(
        tenant_scoped(
            select(func.max(AttendancePeriodLock.period_end)).where(
                AttendancePeriodLock.unlocked_at.is_(None)
            ),
            AttendancePeriodLock,
            user,
        )
    )
    if last_locked is not None and start <= last_locked:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Attendance is locked up to {last_locked:%d %b %Y}. Choose "
                f"{last_locked + timedelta(days=1):%d %b %Y} or later."
            ),
        )


def _unjudged(row: AttendanceDay) -> bool:
    """A day computed while no shift applied, and never corrected by hand."""
    return (
        row.shift_id is None
        and row.status is AttendanceStatus.NEEDS_REGULARISATION
        and not row.is_regularised
    )


def _upsert_day(
    session: AsyncSession,
    user: User,
    employee_id: uuid.UUID,
    shift: Shift | None,
    computed: ComputedDay,
    existing: AttendanceDay | None,
) -> None:
    """Write the derived day.

    Updates in place when a row already exists, so recomputation converges on
    the same values rather than accumulating duplicates.
    """
    values = {
        "shift_id": shift.id if shift is not None else None,
        "first_in": computed.first_in,
        "last_out": computed.last_out,
        "worked_minutes": computed.worked_minutes,
        "status": computed.status,
        "payable_fraction": computed.payable_fraction,
        "late_by_minutes": computed.late_by_minutes,
        "early_by_minutes": computed.early_by_minutes,
        "overtime_minutes": computed.overtime_minutes,
        "is_regularised": computed.is_regularised,
        # Judged afresh; the late-mark rule then runs over the month (late_rule).
        "late_mark_half_day": False,
        "computation_note": computed.note,
        "computed_at": datetime.now(UTC),
    }

    if existing is not None:
        for key, value in values.items():
            setattr(existing, key, value)
        return

    session.add(
        AttendanceDay(
            tenant_id=user.tenant_id,
            employee_id=employee_id,
            attendance_date=computed.attendance_date,
            **values,
        )
    )


# ── LOP feed to payroll ─────────────────────────────────────────────────────


async def get_lop_days(
    session: AsyncSession,
    user: User,
    employee_id: uuid.UUID,
    period_start: date,
    period_end: date,
    *,
    require_lock: bool = True,
) -> Decimal:
    """Loss-of-pay days for one employee over a period.

    Payroll calls this instead of accepting an LOP figure as input.

    Raises:
        AttendanceLockError: when the period is not locked and `require_lock`.
            Refusing is deliberate — falling back to zero would silently
            overpay every employee who had unpaid absence that month.
    """
    if require_lock:
        lock = await active_lock_covering(session, user, period_start, period_end)
        if lock is None:
            raise AttendanceLockError(
                f"Attendance for {period_start} to {period_end} has not been finalised. "
                "Lock the attendance period before running payroll — running without it "
                "would assume zero loss of pay and overpay anyone who had unpaid absence."
            )

    stmt = tenant_scoped(
        select(AttendanceDay).where(
            AttendanceDay.employee_id == employee_id,
            AttendanceDay.attendance_date >= period_start,
            AttendanceDay.attendance_date <= period_end,
        ),
        AttendanceDay,
        user,
    )
    days = (await session.scalars(stmt)).all()

    total = Decimal(0)
    for day in days:
        # A weekly off is always paid. A holiday is paid unless HR marked it
        # unpaid, which attendance records as a zero-payable holiday.
        if day.status is AttendanceStatus.WEEK_OFF:
            continue
        total += Decimal(1) - Decimal(str(day.payable_fraction))
    return total


async def get_payable_days(
    session: AsyncSession,
    user: User,
    employee_id: uuid.UUID,
    period_start: date,
    period_end: date,
) -> Decimal:
    stmt = tenant_scoped(
        select(AttendanceDay).where(
            AttendanceDay.employee_id == employee_id,
            AttendanceDay.attendance_date >= period_start,
            AttendanceDay.attendance_date <= period_end,
        ),
        AttendanceDay,
        user,
    )
    days = (await session.scalars(stmt)).all()
    return sum((Decimal(str(d.payable_fraction)) for d in days), start=Decimal(0))


# ── Period locks ────────────────────────────────────────────────────────────


async def active_lock_covering(
    session: AsyncSession, user: User, start: date, end: date
) -> AttendancePeriodLock | None:
    """An active lock whose period fully contains the requested range."""
    stmt = tenant_scoped(
        select(AttendancePeriodLock).where(
            AttendancePeriodLock.unlocked_at.is_(None),
            AttendancePeriodLock.period_start <= start,
            AttendancePeriodLock.period_end >= end,
        ),
        AttendancePeriodLock,
        user,
    )
    return await session.scalar(stmt)


async def lock_period(
    session: AsyncSession,
    user: User,
    period_start: date,
    period_end: date,
    request: Request | None = None,
) -> AttendancePeriodLock:
    existing = await session.scalar(
        tenant_scoped(
            select(AttendancePeriodLock).where(
                and_(
                    AttendancePeriodLock.period_start == period_start,
                    AttendancePeriodLock.period_end == period_end,
                )
            ),
            AttendancePeriodLock,
            user,
        )
    )
    if existing is not None and existing.is_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Attendance for {period_start} to {period_end} is already locked",
        )

    # Every day that is over must have a computed row before it is frozen: a
    # missing row counts as zero loss of pay, which silently overpays.
    await recompute_range(
        session,
        user,
        employee_ids=None,
        start=period_start,
        end=period_end,
        skip_locked=True,
        missing_only=True,
        request=request,
        commit=False,
    )

    if existing is not None:
        # Re-locking after an unlock reuses the row so the history of lock,
        # unlock and re-lock stays on one record.
        existing.locked_by_user_id = user.id
        existing.locked_at = datetime.now(UTC)
        existing.unlocked_at = None
        existing.unlocked_by_user_id = None
        existing.unlock_reason = None
        lock = existing
    else:
        lock = AttendancePeriodLock(
            tenant_id=user.tenant_id,
            period_start=period_start,
            period_end=period_end,
            locked_by_user_id=user.id,
            locked_at=datetime.now(UTC),
        )
        session.add(lock)

    await session.flush()
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.APPROVE,
        entity_type="attendance_period_lock",
        entity_id=lock.id,
        actor=user,
        changes={"period_start": str(period_start), "period_end": str(period_end)},
        summary=f"Locked attendance for {period_start} to {period_end}",
        request=request,
    )
    await session.commit()
    await session.refresh(lock)
    return lock


async def unlock_period(
    session: AsyncSession,
    user: User,
    lock_id: uuid.UUID,
    reason: str,
    request: Request | None = None,
) -> AttendancePeriodLock:
    """Reopen a locked period. Always audited, naming the actor and the reason."""
    lock = await session.scalar(
        tenant_scoped(
            select(AttendancePeriodLock).where(AttendancePeriodLock.id == lock_id),
            AttendancePeriodLock,
            user,
        )
    )
    if lock is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lock not found")
    if not lock.is_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This period is already unlocked"
        )

    lock.unlocked_by_user_id = user.id
    lock.unlocked_at = datetime.now(UTC)
    lock.unlock_reason = reason

    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="attendance_period_lock",
        entity_id=lock.id,
        actor=user,
        changes={
            "period_start": str(lock.period_start),
            "period_end": str(lock.period_end),
            "reason": reason,
        },
        summary=(f"Unlocked attendance for {lock.period_start} to {lock.period_end} ({reason})"),
        request=request,
    )
    await session.commit()
    await session.refresh(lock)
    return lock


# ── Regularisation ──────────────────────────────────────────────────────────


async def _regularisation(
    session: AsyncSession, user: User, regularisation_id: uuid.UUID
) -> AttendanceRegularisation:
    row = await session.scalar(
        tenant_scoped(
            select(AttendanceRegularisation).where(
                AttendanceRegularisation.id == regularisation_id
            ),
            AttendanceRegularisation,
            user,
        )
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Regularisation not found"
        )
    return row


#: On-duty and work-from-home can be planned; nothing else can be asked ahead.
ADVANCE_KINDS = frozenset({RegularisationKind.ON_DUTY, RegularisationKind.WORK_FROM_HOME})
#: Corrections of a day that happened: what the monthly limit counts.
CORRECTION_KINDS = frozenset({RegularisationKind.MISSED_PUNCH, RegularisationKind.STATUS_CHANGE})


async def corrections_used(
    session: AsyncSession, user: User, employee_id: uuid.UUID, month_of: date
) -> int:
    """Corrections asked for days in this month: pending, approved or rejected.

    Withdrawn ones do not count, and neither do HR's own corrections (applied
    directly, never asked for).
    """
    first = month_of.replace(day=1)
    last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return (
        await session.scalar(
            tenant_scoped(
                select(func.count(AttendanceRegularisation.id)).where(
                    AttendanceRegularisation.employee_id == employee_id,
                    AttendanceRegularisation.attendance_date.between(first, last),
                    AttendanceRegularisation.kind.in_(CORRECTION_KINDS),
                    AttendanceRegularisation.status != RegularisationStatus.CANCELLED,
                    AttendanceRegularisation.applied_directly.is_(False),
                ),
                AttendanceRegularisation,
                user,
            )
        )
        or 0
    )


async def check_correction_allowance(
    session: AsyncSession, user: User, employee_id: uuid.UUID, attendance_date: date
) -> None:
    """Refuse a correction beyond the workspace's monthly limit, saying how many were used."""
    from app.services.attendance import setup

    limit = (await setup.attendance_settings(session, user)).monthly_correction_limit
    if not limit:
        return
    used = await corrections_used(session, user, employee_id, attendance_date)
    if used >= limit:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"You have used all {limit} correction requests for "
                f"{attendance_date:%B %Y}. Ask HR to correct this day; they can change it "
                "directly. On-duty and work-from-home requests are not limited."
            ),
        )


#: How far ahead an on-duty or work-from-home day may be requested.
MAX_ADVANCE_DAYS = 60
#: The longest on-duty / work-from-home range raised in one go.
MAX_RANGE_DAYS = 31

KIND_LABELS = {
    RegularisationKind.MISSED_PUNCH: "missed punch",
    RegularisationKind.STATUS_CHANGE: "attendance correction",
    RegularisationKind.ON_DUTY: "on-duty request",
    RegularisationKind.WORK_FROM_HOME: "work-from-home request",
}

register_event(
    "attendance.regularisation.requested",
    "{employee_name} raised a {kind_label}",
    "{employee_name} has raised a {kind_label} for {attendance_date}: {reason}",
)
register_event(
    "attendance.regularisation.decided",
    "Your {kind_label} was {decision}",
    "Your {kind_label} for {attendance_date} was {decision}.{note_suffix}",
    preferences={Channel.IN_APP: DigestMode.IMMEDIATE, Channel.EMAIL: DigestMode.IMMEDIATE},
)


async def _approver_user_ids(
    session: AsyncSession, user: User, employee_id: uuid.UUID
) -> list[uuid.UUID]:
    """Who is told a request is waiting: the line manager, else HR."""
    manager_id = await session.scalar(
        tenant_scoped(select(Employee.manager_id).where(Employee.id == employee_id), Employee, user)
    )
    if manager_id is not None:
        found = (
            await session.scalars(
                tenant_scoped(
                    select(User.id).where(User.employee_id == manager_id, User.is_active.is_(True)),
                    User,
                    user,
                )
            )
        ).all()
        if found:
            return list(found)
    return list(
        (
            await session.scalars(
                tenant_scoped(
                    select(User.id).where(
                        User.role.in_([UserRole.ADMIN, UserRole.SUB_ADMIN]),
                        User.is_active.is_(True),
                        or_(User.employee_id.is_(None), User.employee_id != employee_id),
                    ),
                    User,
                    user,
                )
            )
        ).all()
    )


async def applies_directly(session: AsyncSession, user: User, employee_id: uuid.UUID) -> bool:
    """Whether this caller's correction to this person's day is the decision itself.

    HR's correction to somebody else's day is: nobody is asked. Their own day
    is only when nobody stands above them. An admin or sub-admin with a manager
    asks, like anyone, and their manager decides — HR does not wave through its
    own missed punch.
    """
    if not permissions.is_hr(user):
        return False
    if user.employee_id is None or employee_id != user.employee_id:
        return True
    manager_id = await session.scalar(
        tenant_scoped(select(Employee.manager_id).where(Employee.id == employee_id), Employee, user)
    )
    return manager_id is None


async def _employee_name(session: AsyncSession, user: User, employee_id: uuid.UUID) -> str:
    employee = await session.scalar(
        tenant_scoped(select(Employee).where(Employee.id == employee_id), Employee, user)
    )
    if employee is None:
        return "An employee"
    return employee.display_name or " ".join(
        part for part in (employee.first_name, employee.last_name) if part
    )


async def require_employed(
    session: AsyncSession, user: User, employee_id: uuid.UUID, first: date, last: date
) -> None:
    """Refuse a day outside the person's employment.

    Attendance is only ever computed from joining to the last working day
    (`recompute_range` clips to it), so a correction outside it would be
    accepted and then change nothing: HR would be told the day was marked
    while the calendar stayed blank.
    """
    employee = await session.scalar(
        tenant_scoped(select(Employee).where(Employee.id == employee_id), Employee, user)
    )
    if employee is None:
        return
    name = await _employee_name(session, user, employee_id)
    if employee.status is EmploymentStatus.PRE_JOINING:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{name} has not joined yet, so there is no attendance to mark.",
        )
    if employee.date_of_joining is not None and first < employee.date_of_joining:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"{name} joined on {employee.date_of_joining:%d %b %Y}. Attendance cannot be "
                f"marked for {first:%d %b %Y}, before they joined."
            ),
        )
    if employee.date_of_exit is not None and last > employee.date_of_exit:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"{name}'s last working day was {employee.date_of_exit:%d %b %Y}. Attendance "
                f"cannot be marked for {last:%d %b %Y}, after they left. If that exit date is "
                "wrong, correct it on their profile first."
            ),
        )


async def _close_waiting_requests(
    session: AsyncSession,
    user: User,
    *,
    employee_id: uuid.UUID,
    attendance_date: date,
    reason: str,
    request: Request | None = None,
) -> None:
    """Close what is still waiting for a day HR is changing directly.

    HR's change is the decision. Left open, its approver could approve the
    request later and, as the newer decision, overwrite what HR set. It is
    closed rather than rejected: nobody turned it down, and it does not count
    against the person's monthly corrections. They are told, with HR's reason.
    The caller commits, so the change and the closing stand or fall together.
    """
    waiting = (
        await session.scalars(
            tenant_scoped(
                select(AttendanceRegularisation).where(
                    AttendanceRegularisation.employee_id == employee_id,
                    AttendanceRegularisation.attendance_date == attendance_date,
                    AttendanceRegularisation.status == RegularisationStatus.PENDING,
                ),
                AttendanceRegularisation,
                user,
            )
        )
    ).all()
    if not waiting:
        return
    subject = await session.scalar(
        tenant_scoped(
            select(User.id).where(User.employee_id == employee_id, User.is_active.is_(True)),
            User,
            user,
        )
    )
    for row in waiting:
        row.status = RegularisationStatus.CANCELLED
        row.approver_user_id = user.id
        row.decided_at = datetime.now(UTC)
        row.decision_note = f"HR changed this day directly: {reason}"
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            action=AuditAction.UPDATE,
            entity_type="attendance_regularisation",
            entity_id=row.id,
            actor=user,
            changes={
                "employee_id": str(employee_id),
                "attendance_date": attendance_date.isoformat(),
                "status": {"old": "pending", "new": "cancelled"},
                "note": row.decision_note,
            },
            summary=(
                f"{KIND_LABELS[row.kind].capitalize()} for {attendance_date} closed: "
                "HR changed the day directly"
            ),
            request=request,
        )
        if subject is not None and subject != user.id:
            await notify(
                session,
                tenant_id=user.tenant_id,
                event_key="attendance.regularisation.decided",
                recipient_user_ids=[subject],
                payload={
                    "kind_label": KIND_LABELS[row.kind],
                    "attendance_date": attendance_date.strftime("%d %b %Y"),
                    "decision": "closed",
                    "note_suffix": f" Note: {row.decision_note}",
                },
                commit=False,
            )


async def raise_regularisation(
    session: AsyncSession,
    user: User,
    *,
    employee_id: uuid.UUID,
    attendance_date: date,
    requested_status: AttendanceStatus,
    reason: str,
    kind: RegularisationKind = RegularisationKind.STATUS_CHANGE,
    requested_first_in: datetime | None = None,
    requested_last_out: datetime | None = None,
    request: Request | None = None,
    commit: bool = True,
) -> AttendanceRegularisation:
    """Raise a correction, missed punch, on-duty or work-from-home request for one day.

    Allowed for a locked period — people forget — but it cannot be approved
    until the period is unlocked, and the approver is told so.

    HR's correction is the decision, not a request: it is applied at once,
    approved by them and the day recomputed. Nobody is asked. Their own day is
    the exception when they have a manager: then it is a request like anyone's,
    and the manager decides (`applies_directly`). A locked period still needs
    its audited unlock first, because the day it changes has been paid. A
    request already waiting for the day does not hold HR up: HR's change closes
    it (`_close_waiting_requests`). Anybody else withdraws it before asking again.
    """
    direct = await applies_directly(session, user, employee_id)
    today = await local_today(session, user)
    if kind in ADVANCE_KINDS:
        if attendance_date > today + timedelta(days=MAX_ADVANCE_DAYS):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    "On-duty and work-from-home can be requested up to "
                    f"{MAX_ADVANCE_DAYS} days ahead."
                ),
            )
    elif attendance_date > today:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A regularisation corrects a day that has happened. This date is in the future.",
        )
    if kind is RegularisationKind.MISSED_PUNCH and (
        requested_first_in is None and requested_last_out is None
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A missed punch needs the time you came in, the time you left, or both.",
        )
    if (
        requested_first_in is not None
        and requested_last_out is not None
        and requested_last_out <= requested_first_in
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The corrected punch-out must be after the corrected punch-in.",
        )
    await require_employed(session, user, employee_id, attendance_date, attendance_date)
    if not direct:
        duplicate = await session.scalar(
            tenant_scoped(
                select(AttendanceRegularisation.id).where(
                    AttendanceRegularisation.employee_id == employee_id,
                    AttendanceRegularisation.attendance_date == attendance_date,
                    AttendanceRegularisation.status == RegularisationStatus.PENDING,
                ),
                AttendanceRegularisation,
                user,
            )
        )
        if duplicate is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"There is already a pending request for {attendance_date}. "
                    "Withdraw it first to ask for something different."
                ),
            )
    if direct:
        lock = await active_lock_covering(session, user, attendance_date, attendance_date)
        if lock is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Attendance for {lock.period_start} to {lock.period_end} is locked for "
                    "payroll. Unlock the period, with a recorded reason, before changing a day "
                    "in it."
                ),
            )
        await _close_waiting_requests(
            session,
            user,
            employee_id=employee_id,
            attendance_date=attendance_date,
            reason=reason,
            request=request,
        )
    elif kind in CORRECTION_KINDS:
        await check_correction_allowance(session, user, employee_id, attendance_date)

    regularisation = AttendanceRegularisation(
        tenant_id=user.tenant_id,
        employee_id=employee_id,
        attendance_date=attendance_date,
        kind=kind,
        requested_status=requested_status,
        requested_first_in=requested_first_in,
        requested_last_out=requested_last_out,
        reason=reason,
    )
    session.add(regularisation)
    await session.flush()

    if direct:
        regularisation.status = RegularisationStatus.APPROVED
        regularisation.approver_user_id = user.id
        regularisation.decided_at = datetime.now(UTC)
        regularisation.applied_directly = True
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            action=AuditAction.APPROVE,
            entity_type="attendance_regularisation",
            entity_id=regularisation.id,
            actor=user,
            changes={
                "employee_id": str(employee_id),
                "attendance_date": attendance_date.isoformat(),
                "kind": kind.value,
                "requested_status": requested_status.value,
                "applied_directly": True,
            },
            summary=f"{KIND_LABELS[kind].capitalize()} for {attendance_date} applied by HR",
            request=request,
        )
        # Same transaction, as an approval: the day must agree with its correction.
        await recompute_range(
            session,
            user,
            employee_ids=[employee_id],
            start=attendance_date,
            end=attendance_date,
            request=request,
            commit=False,
        )
        if commit:
            await session.commit()
            await session.refresh(regularisation)
        return regularisation

    from app.models.approval_rules import ApprovalProcess
    from app.services.approvals import rules

    subject = await session.scalar(
        tenant_scoped(select(Employee).where(Employee.id == employee_id), Employee, user)
    )
    if subject is not None:
        regularisation.approval_chain = await rules.attach(
            session,
            user,
            subject,
            rules.Facts(
                process=ApprovalProcess.REGULARISATION,
                department_id=subject.department_id,
                location_id=subject.location_id,
                category=kind.value,
            ),
        )

    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="attendance_regularisation",
        entity_id=regularisation.id,
        actor=user,
        changes={
            "employee_id": str(employee_id),
            "attendance_date": attendance_date.isoformat(),
            "kind": kind.value,
            "requested_status": requested_status.value,
        },
        summary=f"{KIND_LABELS[kind].capitalize()} raised for {attendance_date}",
        request=request,
    )
    waiting_on = (
        await rules.next_recipients(session, user, regularisation.approval_chain)
        if regularisation.approval_chain
        else await _approver_user_ids(session, user, employee_id)
    )
    recipients = [uid for uid in waiting_on if uid != user.id]
    if recipients:
        await notify(
            session,
            tenant_id=user.tenant_id,
            event_key="attendance.regularisation.requested",
            recipient_user_ids=recipients,
            payload={
                "employee_name": await _employee_name(session, user, employee_id),
                "kind_label": KIND_LABELS[kind],
                "attendance_date": attendance_date.strftime("%d %b %Y"),
                "reason": reason,
            },
            commit=False,
            approval=ApprovalRef("attendance_regularisation", regularisation.id),
        )
    if commit:
        await session.commit()
        await session.refresh(regularisation)
    return regularisation


async def raise_regularisation_range(
    session: AsyncSession,
    user: User,
    *,
    employee_id: uuid.UUID,
    start: date,
    end: date,
    kind: RegularisationKind,
    reason: str,
    requested_status: AttendanceStatus = AttendanceStatus.PRESENT,
    request: Request | None = None,
    days: list[date] | None = None,
) -> list[AttendanceRegularisation]:
    """Several days at once, one regularisation per working day.

    `days`, for HR marking: exactly the days picked on the calendar (any days
    between `start` and `end`), not every day of the stretch.

    On-duty or work-from-home, asked by anyone. Or HR marking a stretch of
    someone's days present, half day or absent: the correction applied at once,
    day by day, exactly as a single-day correction by HR is. Days already
    recorded that way, and days on approved leave, are left as they are; leave
    is changed by cancelling the leave, not by overwriting the day. A request
    waiting on a marked day is closed by the mark, even when the day already
    stands that way; requests on days not marked are never touched.

    Week offs and holidays inside the range are left out: nobody needs
    permission to work from home on a Sunday, and nobody is marked present on
    one.
    """
    marking = kind is RegularisationKind.STATUS_CHANGE
    if marking and not await applies_directly(session, user, employee_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Your own attendance goes to your manager. Ask for each day you need corrected."
                if permissions.is_hr(user)
                else "Only HR marks a range of days. Ask for each day you need corrected."
            ),
        )
    if not marking and kind not in ADVANCE_KINDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Only on-duty and work-from-home can be requested for a range of days.",
        )
    if end < start:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The last day cannot be before the first.",
        )
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Request at most {MAX_RANGE_DAYS} days at a time.",
        )
    recorded: dict[date, AttendanceStatus] = {}
    waiting: set[date] = set()
    if marking:
        if end > await local_today(session, user):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Attendance is marked for days that have happened. Pick dates up to today.",
            )
        waiting = set(
            (
                await session.scalars(
                    tenant_scoped(
                        select(AttendanceRegularisation.attendance_date).where(
                            AttendanceRegularisation.employee_id == employee_id,
                            AttendanceRegularisation.attendance_date.between(start, end),
                            AttendanceRegularisation.status == RegularisationStatus.PENDING,
                        ),
                        AttendanceRegularisation,
                        user,
                    )
                )
            ).all()
        )
        recorded = {
            row.attendance_date: row.status
            for row in (
                await session.scalars(
                    tenant_scoped(
                        select(AttendanceDay).where(
                            AttendanceDay.employee_id == employee_id,
                            AttendanceDay.attendance_date.between(start, end),
                        ),
                        AttendanceDay,
                        user,
                    )
                )
            ).all()
        }
    resolver = await ShiftResolver.load(session, user, [employee_id], start, end)
    holidays = (await holidays_for_employees(session, user, [employee_id], start, end)).get(
        employee_id, {}
    )
    created: list[AttendanceRegularisation] = []
    if days is not None and not marking:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Picked days can only be marked; ask for a range instead.",
        )
    picked = sorted({d for d in days if start <= d <= end}) if days is not None else None
    every_day = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    considered = picked if picked is not None else every_day
    if considered:
        # Refused as a whole, before anything is written, rather than part-way.
        await require_employed(session, user, employee_id, considered[0], considered[-1])
    for day in considered:
        if resolver.resolve(employee_id, day).is_off(day) or day in holidays:
            continue
        if marking and recorded.get(day) is AttendanceStatus.ON_LEAVE:
            continue
        # Already so, with nothing waiting that could change it afterwards.
        if marking and recorded.get(day) is requested_status and day not in waiting:
            continue
        created.append(
            await raise_regularisation(
                session,
                user,
                employee_id=employee_id,
                attendance_date=day,
                requested_status=requested_status if marking else AttendanceStatus.PRESENT,
                reason=reason,
                kind=kind,
                request=request,
                commit=False,
            )
        )
    if not created:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Every day in that range is a week off, a holiday, on leave, or already marked "
                "that way."
                if marking
                else "Every day in that range is a week off or a holiday."
            ),
        )
    await session.commit()
    for row in created:
        await session.refresh(row)
    return created


async def cancel_regularisation(
    session: AsyncSession,
    user: User,
    regularisation_id: uuid.UUID,
    *,
    request: Request | None = None,
) -> AttendanceRegularisation:
    """Withdraw a pending request. Only the person who raised it can."""
    regularisation = await _regularisation(session, user, regularisation_id)
    if user.employee_id is None or regularisation.employee_id != user.employee_id:
        raise permissions.forbidden("Only the person a regularisation is about can withdraw it.")
    if regularisation.status is not RegularisationStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This request was already {regularisation.status.value}",
        )
    regularisation.status = RegularisationStatus.CANCELLED
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="attendance_regularisation",
        entity_id=regularisation.id,
        actor=user,
        summary=f"Regularisation for {regularisation.attendance_date} withdrawn",
        request=request,
    )
    await session.commit()
    await session.refresh(regularisation)
    return regularisation


async def decide_regularisation(
    session: AsyncSession,
    user: User,
    regularisation_id: uuid.UUID,
    *,
    approve: bool,
    note: str | None = None,
    request: Request | None = None,
    commit: bool = True,
    deliver: bool | None = None,
) -> AttendanceRegularisation:
    """Approve or reject; an approval recomputes the day in the same transaction.

    Only its approver may decide, or somebody standing in for them, and never
    for themselves: the chain's current step, or the direct manager of a request
    from before chains. HR decides one only where nobody else can; otherwise HR
    marks the day itself. An approval inside a locked payroll period is refused:
    it would change a paid day, and that needs the audited unlock first.

    `commit=False` leaves the commit to a caller deciding several, and
    `deliver` is passed to `notify` (left out, the notices go in the background).
    """
    from app.services.approvals import rules, waiting
    from app.services.leave import engine as chain_engine

    regularisation = await _regularisation(session, user, regularisation_id)
    chain = list(regularisation.approval_chain or [])
    if user.employee_id is not None and user.employee_id == regularisation.employee_id:
        raise permissions.forbidden("Somebody else decides your own regularisation.")
    if regularisation.status is RegularisationStatus.PENDING:
        if regularisation.id not in await waiting.corrections_to_decide(
            session, user, [regularisation]
        ):
            index = chain_engine.current_step(chain)
            approver = chain[index].get("approver_name") if index is not None else None
            raise permissions.forbidden(
                f"This correction is waiting on {approver or 'their manager'}. "
                "Only they, or somebody standing in for them, can decide it."
            )
    elif not chain:
        # Already decided, which the check below says: only to those who may know.
        await permissions.require_manager_or_hr(
            session,
            user,
            regularisation.employee_id,
            detail="Only this person's manager can decide their regularisation.",
        )
    if regularisation.status is not RegularisationStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This request was already {regularisation.status.value}",
        )
    if not approve and not (note or "").strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Say why the regularisation is rejected.",
        )
    final_step = not chain or chain_engine.current_step(chain) == len(chain) - 1
    if approve and final_step:
        lock = await active_lock_covering(
            session, user, regularisation.attendance_date, regularisation.attendance_date
        )
        if lock is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Attendance for {lock.period_start} to {lock.period_end} is locked for "
                    "payroll. HR must unlock the period, with a recorded reason, before this "
                    "correction can change the day."
                ),
            )

    if chain:
        # `hr_may`: whether this caller decides it was settled above, more
        # strictly than the general rule, which lets HR stand in anywhere.
        chain, outcome = await rules.decide(
            session, user, chain, approve=approve, note=(note or "").strip() or None, hr_may=True
        )
        regularisation.approval_chain = chain
        if outcome == "advanced":
            await audit.record(
                session,
                tenant_id=user.tenant_id,
                action=AuditAction.APPROVE,
                entity_type="attendance_regularisation",
                entity_id=regularisation.id,
                actor=user,
                changes={"step": "approved", "note": (note or "").strip() or None},
                summary=(
                    f"Regularisation for {regularisation.attendance_date}: step approved, "
                    "passed to the next approver"
                ),
                request=request,
            )
            following = [
                uid for uid in await rules.next_recipients(session, user, chain) if uid != user.id
            ]
            if following:
                await notify(
                    session,
                    tenant_id=user.tenant_id,
                    event_key="attendance.regularisation.requested",
                    recipient_user_ids=following,
                    payload={
                        "employee_name": await _employee_name(
                            session, user, regularisation.employee_id
                        ),
                        "kind_label": KIND_LABELS[regularisation.kind],
                        "attendance_date": regularisation.attendance_date.strftime("%d %b %Y"),
                        "reason": regularisation.reason,
                    },
                    commit=False,
                    approval=ApprovalRef("attendance_regularisation", regularisation.id),
                    deliver=deliver,
                )
            if commit:
                await session.commit()
                await session.refresh(regularisation)
            return regularisation

    regularisation.status = (
        RegularisationStatus.APPROVED if approve else RegularisationStatus.REJECTED
    )
    regularisation.approver_user_id = user.id
    regularisation.decided_at = datetime.now(UTC)
    regularisation.decision_note = (note or "").strip() or None

    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.APPROVE if approve else AuditAction.REJECT,
        entity_type="attendance_regularisation",
        entity_id=regularisation.id,
        actor=user,
        changes={"note": regularisation.decision_note},
        summary=(
            f"Regularisation for {regularisation.attendance_date} "
            f"{'approved' if approve else 'rejected'}"
        ),
        request=request,
    )

    if approve:
        # Same transaction: an approval whose recompute failed would leave the
        # record disagreeing with its own regularisation.
        await recompute_range(
            session,
            user,
            employee_ids=[regularisation.employee_id],
            start=regularisation.attendance_date,
            end=regularisation.attendance_date,
            request=request,
            commit=False,
        )

    subject = await session.scalar(
        tenant_scoped(
            select(User.id).where(
                User.employee_id == regularisation.employee_id, User.is_active.is_(True)
            ),
            User,
            user,
        )
    )
    if subject is not None:
        await notify(
            session,
            tenant_id=user.tenant_id,
            event_key="attendance.regularisation.decided",
            recipient_user_ids=[subject],
            payload={
                "kind_label": KIND_LABELS[regularisation.kind],
                "attendance_date": regularisation.attendance_date.strftime("%d %b %Y"),
                "decision": "approved" if approve else "rejected",
                "note_suffix": (
                    f" Note: {regularisation.decision_note}" if regularisation.decision_note else ""
                ),
            },
            commit=False,
            deliver=deliver,
        )

    if commit:
        await session.commit()
        await session.refresh(regularisation)
    return regularisation


async def decide_regularisations(
    session: AsyncSession,
    user: User,
    regularisation_ids: list[uuid.UUID],
    *,
    approve: bool,
    note: str | None = None,
    request: Request | None = None,
) -> list[RegularisationOutcome]:
    """Decide several the same way, each under the rules for deciding one.

    One that cannot be decided (its period is locked, somebody decided it
    meanwhile, it is the caller's own) is left exactly as it was and reported
    with the reason; it does not hold up the rest. Each is decided in its own
    savepoint, so a refusal leaves nothing half-written, and every decision
    commits together with its audit row and its recomputed day.

    Notices are queued for the delivery job: nobody waits here while a mail
    relay takes each one in turn.
    """
    ids = list(dict.fromkeys(regularisation_ids))
    # Held until the commit, so a second click (or another approver at the same
    # moment) waits, then finds these decided instead of deciding them again.
    # Always in the same order, so two overlapping selections cannot deadlock here.
    await session.execute(
        tenant_scoped(
            select(AttendanceRegularisation.id)
            .where(AttendanceRegularisation.id.in_(ids))
            .order_by(AttendanceRegularisation.id)
            .with_for_update(),
            AttendanceRegularisation,
            user,
        )
    )
    outcomes: list[RegularisationOutcome] = []
    for regularisation_id in ids:
        try:
            async with session.begin_nested():
                decided = await decide_regularisation(
                    session,
                    user,
                    regularisation_id,
                    approve=approve,
                    note=note,
                    request=request,
                    commit=False,
                    deliver=False,
                )
        except HTTPException as exc:
            outcomes.append(
                RegularisationOutcome(
                    id=regularisation_id, outcome="failed", detail=str(exc.detail)
                )
            )
            continue
        # Still pending after an approval: a later step of its chain has it now.
        outcomes.append(
            RegularisationOutcome(
                id=regularisation_id,
                outcome=(
                    "advanced"
                    if decided.status is RegularisationStatus.PENDING
                    else "approved"
                    if decided.status is RegularisationStatus.APPROVED
                    else "rejected"
                ),
            )
        )
    await session.commit()
    return outcomes


# ── Self-service punch rules ────────────────────────────────────────────────


def punch_source_for(
    user: User,
    *,
    employee_id: uuid.UUID,
    punched_at: datetime | None,
    source: PunchSource | None,
    device_id: str | None,
    has_coordinates: bool,
) -> PunchSource:
    """Decide the source of a punch recorded through the API, and refuse forgery.

    A punch somebody records for themselves — HR included — is timestamped by
    the server and comes from the web or a phone. A back-dated "biometric" punch
    typed in by the person it is about is not an observation of anything.
    HR recording a punch for somebody else (a manual correction) may set the
    time and the source.
    """
    default = PunchSource.MOBILE_GEO if has_coordinates else PunchSource.WEB
    acting_for_self = user.employee_id is not None and employee_id == user.employee_id
    if permissions.is_hr(user) and not acting_for_self:
        return source or PunchSource.MANUAL
    if punched_at is not None or device_id is not None:
        raise permissions.forbidden(
            "A punch you record for yourself is timestamped by the server. "
            "To correct a past day, raise a regularisation."
        )
    if source not in (None, PunchSource.WEB, PunchSource.MOBILE_GEO):
        raise permissions.forbidden(
            "A punch you record for yourself comes from the web or your phone."
        )
    return source or default


async def require_location_if_configured(
    session: AsyncSession,
    user: User,
    *,
    source: PunchSource,
    has_coordinates: bool,
    accuracy_metres: float | None = None,
) -> None:
    """Refuse a self-service punch without a good enough location when the workspace requires one.

    Only punches people make for themselves from the web or the app: devices,
    imports and HR's manual corrections carry no browser to ask. A location
    reported as less accurate than `location_accuracy_metres` (when set) is refused too
    (the punch screens keep the button off until a good fix arrives). A
    client that sends no accuracy (an app build from before 2026-11-26) is
    taken at its word.
    """
    if source not in (PunchSource.WEB, PunchSource.MOBILE_GEO):
        return
    tenant = await session.get(Tenant, user.tenant_id)
    raw = ((tenant.settings or {}).get("attendance") or {}) if tenant else {}
    # The same defaults as `AttendanceSettings`.
    mode = raw.get("location_mode", "required")
    if mode != "required":
        return
    if not has_coordinates:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Your company records a location with every punch. Allow location access "
                "for this site in your browser, then punch again."
            ),
        )
    check_accuracy(accuracy_metres, raw.get("location_accuracy_metres"))


def refuse_fake_location(is_mocked: bool) -> None:
    """Refuse a location the phone itself flagged as coming from a fake-GPS app."""
    if is_mocked:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Your phone says this location comes from a fake location app. Turn it off "
                "(Settings, Developer options, Select mock location app, No app) and try again."
            ),
        )


def check_accuracy(accuracy_metres: float | None, needed: int | None) -> None:
    """Refuse a location less accurate than the workspace asks for (None: no limit)."""
    if needed is None:
        return
    needed = int(needed)
    if accuracy_metres is not None and accuracy_metres > needed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Your location is only accurate to about {round(accuracy_metres)} m; your "
                f"company needs it within {needed} m. Turn on precise location, step near a "
                "window or outside, wait a moment and try again."
            ),
        )


# ── Bulk import ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ImportRow:
    row: int
    employee_code: str
    punched_at: datetime
    direction: PunchDirection
    device_id: str | None
    raw: dict[str, Any]


async def import_punch_rows(
    session: AsyncSession,
    user: User,
    rows: list[ImportRow],
    *,
    errors: list[dict[str, Any]] | None = None,
    request: Request | None = None,
) -> dict[str, Any]:
    """Store normalised punch rows; report per-row problems instead of failing.

    Deduplicates on (employee, timestamp, direction) against what is already
    stored and within the file, so importing the same export twice adds nothing.
    """
    all_errors: list[dict[str, Any]] = list(errors or [])
    codes = {r.employee_code for r in rows}
    by_code: dict[str, uuid.UUID] = {}
    if codes:
        stmt = tenant_scoped(
            select(Employee.id, Employee.employee_code).where(
                Employee.employee_code.in_(codes), Employee.deleted_at.is_(None)
            ),
            Employee,
            user,
        )
        by_code = {code: eid for eid, code in (await session.execute(stmt)).all()}

    existing: set[tuple[uuid.UUID, datetime, PunchDirection]] = set()
    known = [r for r in rows if r.employee_code in by_code]
    if known:
        stmt = tenant_scoped(
            select(
                AttendancePunch.employee_id,
                AttendancePunch.punched_at,
                AttendancePunch.direction,
            ).where(
                AttendancePunch.employee_id.in_({by_code[r.employee_code] for r in known}),
                AttendancePunch.punched_at >= min(r.punched_at for r in known),
                AttendancePunch.punched_at <= max(r.punched_at for r in known),
            ),
            AttendancePunch,
            user,
        )
        existing = {
            (eid, at, direction) for eid, at, direction in (await session.execute(stmt)).all()
        }

    imported = 0
    duplicates = 0
    unknown: set[str] = set()
    seen: set[tuple[uuid.UUID, datetime, PunchDirection]] = set()

    for row in rows:
        employee_id = by_code.get(row.employee_code)
        if employee_id is None:
            unknown.add(row.employee_code)
            all_errors.append(
                {
                    "row": row.row,
                    "employee_code": row.employee_code,
                    "error": f"No employee with code {row.employee_code}. The row was skipped.",
                }
            )
            continue
        key = (employee_id, row.punched_at, row.direction)
        if key in existing or key in seen:
            duplicates += 1
            continue
        seen.add(key)
        await record_punch(
            session,
            user,
            employee_id=employee_id,
            punched_at=row.punched_at,
            direction=row.direction,
            source=PunchSource.IMPORT,
            device_id=row.device_id,
            raw_payload=row.raw,
            commit=False,
        )
        imported += 1

    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="attendance_punch",
        actor=user,
        changes={
            "imported": imported,
            "duplicates": duplicates,
            "unknown_codes": sorted(unknown),
            "row_errors": len(all_errors),
        },
        summary=(
            f"Imported {imported} punch(es); {duplicates} duplicate(s) skipped; "
            f"{len(all_errors)} row(s) with problems"
        ),
        request=request,
    )
    await session.commit()
    return {
        "imported": imported,
        "duplicates": duplicates,
        "skipped_unknown_employee": sorted(unknown),
        "errors": sorted(all_errors, key=lambda e: e["row"]),
    }


# ── Scheduler entry point ───────────────────────────────────────────────────


async def nightly_recompute(session: AsyncSession, user: User, *, as_of: date) -> dict[str, Any]:
    """The nightly job's body for one tenant.

    Recomputes the last three days — a night shift that started the day before
    yesterday only closes its window yesterday morning — and backfills any day
    since the start of last month that has no row yet (the server was down, the
    job was added mid-month, someone joined with a back-dated joining date).
    Locked days are skipped, never unlocked. Idempotent.
    """
    recent_start = as_of - timedelta(days=3)
    recent_end = as_of - timedelta(days=1)
    written = await recompute_range(
        session,
        user,
        employee_ids=None,
        start=recent_start,
        end=recent_end,
        skip_locked=True,
        commit=False,
    )
    backfill_start = (as_of.replace(day=1) - timedelta(days=1)).replace(day=1)
    backfilled = 0
    if backfill_start < recent_start:
        backfilled = await recompute_range(
            session,
            user,
            employee_ids=None,
            start=backfill_start,
            end=recent_start - timedelta(days=1),
            skip_locked=True,
            missing_only=True,
            commit=False,
        )
    await session.commit()
    return {
        "from": recent_start.isoformat(),
        "to": recent_end.isoformat(),
        "days_computed": written,
        "days_backfilled": backfilled,
        "backfill_from": backfill_start.isoformat(),
    }


# ── Timezones ───────────────────────────────────────────────────────────────

#: Where an employee with no work location is judged. The product is
#: India-first; a tenant elsewhere sets `settings["timezone"]`.
DEFAULT_TIMEZONE = "Asia/Kolkata"


def _zone(name: str | None, fallback: tzinfo = UTC) -> tzinfo:
    if not name:
        return fallback
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return fallback


async def tenant_timezone(session: AsyncSession, user: User) -> tzinfo:
    tenant = await session.get(Tenant, user.tenant_id)
    name = ((tenant.settings or {}).get("timezone") if tenant else None) or DEFAULT_TIMEZONE
    return _zone(name, ZoneInfo(DEFAULT_TIMEZONE))


async def local_today(session: AsyncSession, user: User) -> date:
    """Today where the workspace is — not the server's UTC date.

    Between midnight and 05:30 IST the UTC date is still yesterday; using it
    let people "regularise" tomorrow and hid today's punches.
    """
    return datetime.now(await tenant_timezone(session, user)).date()


async def employee_timezones(
    session: AsyncSession, user: User, employee_ids: list[uuid.UUID] | set[uuid.UUID]
) -> dict[uuid.UUID, tzinfo]:
    """Where each person works, as a timezone.

    Shift times are wall-clock times at the place of work. Comparing a 09:00
    shift start with a punch stored in UTC as if both were UTC marks everybody
    in India five and a half hours early — so the location's timezone is
    applied, and someone with no location is judged in the workspace's zone
    (India by default), never in UTC.
    """
    ids = list(employee_ids)
    if not ids:
        return {}
    fallback = await tenant_timezone(session, user)
    stmt = tenant_scoped(
        select(Employee.id, Location.timezone)
        .outerjoin(Location, Location.id == Employee.location_id)
        .where(Employee.id.in_(ids)),
        Employee,
        user,
    )
    zones = {eid: _zone(name, fallback) for eid, name in (await session.execute(stmt)).all()}
    return {eid: zones.get(eid, fallback) for eid in ids}
