"""The daily attendance computation.

Pure functions over already-fetched data: no session, no I/O. The database work
lives in `service.py`. Keeping the arithmetic separable is what makes the night
shift case testable, and the night shift case is the one that breaks in
production.

═══════════════════════════════════════════════════════════════════════════════
NIGHT SHIFTS
═══════════════════════════════════════════════════════════════════════════════

When a shift spans midnight — 22:00 to 06:00 — the punches for one *working*
day fall on two *calendar* days. An OUT punch at 02:00 on the 5th belongs to
the AttendanceDay of the 4th.

The rule implemented here: for a night shift on date D, the attendance window
runs from `D + start_time` to `D+1 + end_time`, plus a tolerance on each side
for early arrival and late departure. A punch is attributed to the working day
whose window contains it.

For a day shift the window is simply D's start to D's end, with the same
tolerance. This means a day-shift employee who stays until 23:30 still has that
OUT attributed to that day, which is what an employee expects.
═══════════════════════════════════════════════════════════════════════════════

Resolution order, from the slice spec, and it matters — a holiday that is also
a week off is a holiday, and approved leave beats a stray punch:

    1. Holiday calendar for the employee's location  → HOLIDAY
    2. Weekly off from shift or roster               → WEEK_OFF
    3. Approved leave for that date                  → ON_LEAVE
       (an approved Holiday or Week off request      → HOLIDAY / WEEK_OFF)
       Somebody who does not punch                   → PRESENT
    4. Pair punches, compute worked minutes
    5. Apply thresholds                              → PRESENT / HALF_DAY / ABSENT
    6. Apply grace periods before marking late/early
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import Decimal

from app.models.attendance import (
    AttendanceStatus,
    PunchDirection,
    RegularisationKind,
    Shift,
    shift_off_on,
)

__all__ = [
    "ComputedDay",
    "DayInputs",
    "PunchRecord",
    "attendance_window",
    "compute_day",
    "scheduled_minutes",
]

# How far before a shift starts, and after it ends, a punch still counts as
# belonging to that working day. Generous on purpose: an employee who arrives
# an hour early has not started a different day.
_EARLY_TOLERANCE = timedelta(hours=4)
_LATE_TOLERANCE = timedelta(hours=6)


@dataclass(frozen=True, slots=True)
class PunchRecord:
    """A punch, reduced to what the computation needs."""

    punched_at: datetime
    direction: PunchDirection


@dataclass(frozen=True, slots=True)
class DayInputs:
    """Everything needed to compute one employee-day."""

    employee_id: object
    attendance_date: date
    shift: Shift | None
    punches: list[PunchRecord] = field(default_factory=list)
    is_holiday: bool = False
    holiday_name: str | None = None
    #: An unpaid holiday is still a day off, but loss of pay unless worked.
    holiday_is_paid: bool = True
    # An approved leave covering this date, and whether it is a half day.
    on_approved_leave: bool = False
    leave_is_half_day: bool = False
    leave_is_paid: bool = True
    #: The approved request was for a Holiday or Week off rather than leave:
    #: the day is that, and paid (`LeaveType.marks_day_as`).
    leave_marks_day_as: AttendanceStatus | None = None
    # An approved regularisation overriding the derived status, and the in and
    # out times it corrected, when it was fixing a missed punch.
    regularised_status: AttendanceStatus | None = None
    regularised_kind: RegularisationKind | None = None
    #: HR marked the day themselves rather than approving a request.
    regularised_directly: bool = False
    regularised_first_in: datetime | None = None
    regularised_last_out: datetime | None = None
    # A roster rotation day with no shift: a week off even though no shift is
    # in force to carry weekly-off days.
    roster_week_off: bool = False
    # A week off or holiday inside unpaid leave under the sandwich rule: the
    # leave charged it, so it is loss of pay rather than a paid off day.
    sandwiched_unpaid_leave: bool = False
    #: The person does not punch (`PunchExemption`): a working day is present
    #: whatever the punches show, so it is never absent or a missed punch.
    punch_not_required: bool = False
    # Shift times are wall-clock times where the person works.
    timezone: tzinfo = UTC


@dataclass(frozen=True, slots=True)
class ComputedDay:
    attendance_date: date
    status: AttendanceStatus
    payable_fraction: Decimal
    worked_minutes: int = 0
    first_in: datetime | None = None
    last_out: datetime | None = None
    late_by_minutes: int = 0
    early_by_minutes: int = 0
    overtime_minutes: int = 0
    is_regularised: bool = False
    note: str = ""

    @property
    def is_lop(self) -> bool:
        """Whether this day costs the employee pay.

        A half day on leave-without-pay contributes 0.5 LOP days, so LOP is
        derived from `payable_fraction` rather than from the status alone.
        """
        return self.status in {AttendanceStatus.LOP, AttendanceStatus.ABSENT}

    @property
    def lop_fraction(self) -> Decimal:
        if self.status in {
            AttendanceStatus.HOLIDAY,
            AttendanceStatus.WEEK_OFF,
        }:
            return Decimal(0)
        return Decimal(1) - self.payable_fraction


def _combine(day: date, at: time, tz: tzinfo = UTC) -> datetime:
    return datetime.combine(day, at, tzinfo=tz)


def attendance_window(
    shift: Shift, working_day: date, tz: tzinfo = UTC
) -> tuple[datetime, datetime]:
    """The datetime range whose punches belong to `working_day`.

    For a night shift the window crosses midnight into the next calendar day.
    This is the single rule that makes an 02:00 OUT attach to the previous
    day's record.
    """
    start = _combine(working_day, shift.start_time, tz)

    if shift.is_night_shift or shift.end_time <= shift.start_time:
        # Ends on the following calendar day.
        end = _combine(working_day + timedelta(days=1), shift.end_time, tz)
    else:
        end = _combine(working_day, shift.end_time, tz)

    return start - _EARLY_TOLERANCE, end + _LATE_TOLERANCE


def _is_weekly_off(shift: Shift | None, day: date) -> bool:
    if shift is None:
        return False
    # Every-week offs and alternate ones (2nd and 4th Saturday).
    return shift_off_on(shift, day)


def _stretches(
    punches: list[PunchRecord],
) -> tuple[list[tuple[datetime, datetime]], datetime | None, datetime | None, bool]:
    """Pair INs with OUTs into worked stretches.

    Returns `(stretches, first_in, last_out, has_unpaired)`.

    A repeated tap is read as a mistake, not as a missing punch, because that
    is what it almost always is on a phone:

    * IN, IN, OUT — the second IN was tapped while already in. The person has
      been at work since the first IN, so the stretch runs from the first IN.
      (Restarting at the second IN turned 11:04 → 18:34 into one minute.)
    * IN, OUT, OUT — the first OUT was tapped early by mistake; the stretch
      runs to the later OUT.

    What stays unpaired, and goes to a human: an IN never closed by an OUT
    (forgot to punch out), and an OUT with no IN before it at all.
    """
    ordered = sorted(punches, key=lambda p: p.punched_at)

    stretches: list[tuple[datetime, datetime]] = []
    open_in: datetime | None = None
    first_in: datetime | None = None
    last_out: datetime | None = None
    has_unpaired = False

    for punch in ordered:
        if punch.direction is PunchDirection.IN:
            if open_in is None:
                open_in = punch.punched_at
            if first_in is None:
                first_in = punch.punched_at
        else:
            if open_in is not None:
                stretches.append((open_in, punch.punched_at))
                open_in = None
            elif stretches:
                # A second OUT straight after an OUT extends that stretch.
                start, _ = stretches[-1]
                stretches[-1] = (start, punch.punched_at)
            else:
                # An OUT with no IN before it.
                has_unpaired = True
            last_out = punch.punched_at

    if open_in is not None:
        has_unpaired = True

    return stretches, first_in, last_out, has_unpaired


def _hm(minutes: int) -> str:
    """Minutes the way people read a working day: 3h 28m."""
    hours, rest = divmod(max(0, minutes), 60)
    return f"{hours}h {rest:02d}m" if hours else f"{rest}m"


def _minutes(stretches: list[tuple[datetime, datetime]]) -> int:
    total = sum((end - start for start, end in stretches), timedelta())
    return int(total.total_seconds() // 60)


def _pair_punches(
    punches: list[PunchRecord],
) -> tuple[int, datetime | None, datetime | None, bool]:
    """Pair INs with OUTs and total the worked minutes.

    Returns `(worked_minutes, first_in, last_out, has_unpaired)`.

    An unpaired IN does not silently become a zero-hours day: the caller turns
    `has_unpaired` into NEEDS_REGULARISATION so a human looks at it. Someone who
    forgot to punch out worked that day; recording them absent is both wrong and
    the fastest way to lose employees' trust in the system.
    """
    stretches, first_in, last_out, has_unpaired = _stretches(punches)
    return _minutes(stretches), first_in, last_out, has_unpaired


def compute_day(inputs: DayInputs) -> ComputedDay:
    """Compute one employee-day.

    Deterministic: the same inputs always produce the same result, which is
    what makes recomputation idempotent.
    """
    day = inputs.attendance_date
    shift = inputs.shift

    # ── An approved regularisation wins outright ────────────────────────────
    if inputs.regularised_status is not None:
        return _regularised(inputs)

    # ── Sandwiched inside unpaid leave ──────────────────────────────────────
    if inputs.sandwiched_unpaid_leave:
        return ComputedDay(
            attendance_date=day,
            status=AttendanceStatus.LOP,
            payable_fraction=Decimal(0),
            note="Off day inside leave without pay (sandwich rule)",
        )

    # ── 1. Holiday ──────────────────────────────────────────────────────────
    if inputs.is_holiday:
        name = inputs.holiday_name or "Public holiday"
        if not inputs.holiday_is_paid:
            return _rest_day(
                inputs, AttendanceStatus.HOLIDAY, f"{name} (unpaid holiday)", paid=False
            )
        return _rest_day(inputs, AttendanceStatus.HOLIDAY, name)

    # ── 2. Weekly off ───────────────────────────────────────────────────────
    if inputs.roster_week_off or _is_weekly_off(shift, day):
        return _rest_day(inputs, AttendanceStatus.WEEK_OFF, "Weekly off")

    # ── 3. Approved leave — beats any punch ─────────────────────────────────
    # Someone on approved leave who walks in and badges is still on leave. The
    # approval is the authority; the punch is noise.
    if inputs.on_approved_leave:
        if inputs.leave_marks_day_as is not None:
            # An approved Holiday or Week off request: a paid day off of that
            # kind. Like leave, a punch on it is noise — not overtime, which
            # would earn comp-off for a day the person asked to have off.
            holiday = inputs.leave_marks_day_as is AttendanceStatus.HOLIDAY
            kind = "Holiday" if holiday else "Week off"
            return ComputedDay(
                attendance_date=day,
                status=inputs.leave_marks_day_as,
                payable_fraction=Decimal(1),
                note=f"{kind} (approved request)",
            )
        if inputs.leave_is_half_day:
            # A half day on *paid* leave is a fully payable day: the employee
            # works one half and the leave balance covers the other. On
            # *unpaid* leave only the worked half is payable, so the other half
            # is loss of pay.
            return ComputedDay(
                attendance_date=day,
                status=(
                    AttendanceStatus.ON_LEAVE if inputs.leave_is_paid else AttendanceStatus.HALF_DAY
                ),
                payable_fraction=Decimal(1) if inputs.leave_is_paid else Decimal("0.5"),
                note=(
                    "Half day on approved paid leave"
                    if inputs.leave_is_paid
                    else "Half day on approved leave without pay"
                ),
            )
        return ComputedDay(
            attendance_date=day,
            status=AttendanceStatus.ON_LEAVE if inputs.leave_is_paid else AttendanceStatus.LOP,
            payable_fraction=Decimal(1) if inputs.leave_is_paid else Decimal(0),
            note="Approved leave" if inputs.leave_is_paid else "Approved leave without pay",
        )

    # ── Somebody who does not punch ─────────────────────────────────────────
    # Their attendance is not tracked by punches: a working day is present, so
    # nobody asks them to regularise it and payroll pays it. A punch they make
    # anyway is shown, never judged: not late, not short, not overtime.
    if inputs.punch_not_required:
        return _not_tracked(inputs)

    # ── No shift assigned: cannot judge the day ─────────────────────────────
    if shift is None:
        return ComputedDay(
            attendance_date=day,
            status=AttendanceStatus.NEEDS_REGULARISATION,
            payable_fraction=Decimal(0),
            note="No shift assigned for this date — attendance cannot be evaluated",
        )

    # ── 4. Pair punches ─────────────────────────────────────────────────────
    stretches, first_in, last_out, has_unpaired = _stretches(inputs.punches)
    worked_minutes = _minutes(stretches)

    if not inputs.punches:
        return ComputedDay(
            attendance_date=day,
            status=AttendanceStatus.ABSENT,
            payable_fraction=Decimal(0),
            note="No punches recorded",
        )

    if has_unpaired:
        return ComputedDay(
            attendance_date=day,
            status=AttendanceStatus.NEEDS_REGULARISATION,
            payable_fraction=Decimal(0),
            worked_minutes=worked_minutes,
            first_in=first_in,
            last_out=last_out,
            note=(
                "A punch is unpaired — most likely a missed punch out. "
                "Raise a regularisation rather than treating this as an absence."
            ),
        )

    # The shift's break is working time: nothing is taken off what the punches
    # show. 10:15 in to 18:30 out is 8h 15m worked, not 7h 15m.

    # ── 5. Thresholds ───────────────────────────────────────────────────────
    if worked_minutes >= shift.full_day_threshold_minutes:
        status = AttendanceStatus.PRESENT
        payable = Decimal(1)
        note = "Full day"
    elif worked_minutes >= shift.half_day_threshold_minutes:
        status = AttendanceStatus.HALF_DAY
        payable = Decimal("0.5")
        note = (
            f"Half day: worked {_hm(worked_minutes)}; a full day needs "
            f"{_hm(shift.full_day_threshold_minutes)}"
        )
    else:
        status = AttendanceStatus.ABSENT
        payable = Decimal(0)
        note = (
            f"Absent: worked {_hm(worked_minutes)}; a half day needs "
            f"{_hm(shift.half_day_threshold_minutes)}"
        )

    # ── 6. Grace ────────────────────────────────────────────────────────────
    # Grace is forgiveness, not a shifted start: 8 minutes late against a
    # 10-minute grace is 0 late, 12 minutes late is 12 — not 2.
    late_by, early_by = _late_and_early(shift, day, first_in, last_out, inputs.timezone)

    return ComputedDay(
        attendance_date=day,
        status=status,
        payable_fraction=payable,
        worked_minutes=worked_minutes,
        first_in=first_in,
        last_out=last_out,
        late_by_minutes=late_by,
        early_by_minutes=early_by,
        overtime_minutes=(
            _overtime(shift, worked_minutes) if status is AttendanceStatus.PRESENT else 0
        ),
        note=note,
    )


def _rest_day(
    inputs: DayInputs, rest_status: AttendanceStatus, note: str, *, paid: bool = True
) -> ComputedDay:
    """A holiday or weekly off: payable whatever happens, and any work on it is overtime.

    An unpaid holiday (`paid=False`) is the exception: not payable unless the
    person worked it, and then the work is the day's pay rather than overtime.

    Work on a rest day is recorded rather than discarded: every worked minute is
    beyond the (zero) scheduled minutes, so it is all overtime. Whether that
    overtime is counted and paid is the overtime policy's decision, not this
    one's. An unpaired punch on a rest day leaves the day as it is — nobody is
    asked to regularise a day off.
    """
    if inputs.punches:
        stretches, first_in, last_out, has_unpaired = _stretches(inputs.punches)
        worked = _minutes(stretches)
        if not has_unpaired and worked > 0:
            return ComputedDay(
                attendance_date=inputs.attendance_date,
                status=rest_status,
                payable_fraction=Decimal(1),
                worked_minutes=worked,
                first_in=first_in,
                last_out=last_out,
                overtime_minutes=worked if paid else 0,
                note=f"{note} — worked {worked} minutes",
            )
    return ComputedDay(
        attendance_date=inputs.attendance_date,
        status=rest_status,
        payable_fraction=Decimal(1) if paid else Decimal(0),
        note=note,
    )


def _not_tracked(inputs: DayInputs) -> ComputedDay:
    """A working day for somebody who does not punch: present and paid."""
    stretches, first_in, last_out, _unpaired = _stretches(inputs.punches)
    return ComputedDay(
        attendance_date=inputs.attendance_date,
        status=AttendanceStatus.PRESENT,
        payable_fraction=Decimal(1),
        worked_minutes=_minutes(stretches),
        first_in=first_in,
        last_out=last_out,
        note="Punch not required",
    )


def scheduled_minutes(shift: Shift) -> int:
    """The shift's working minutes: start to end. The break is working time."""
    start = datetime.combine(date(2000, 1, 1), shift.start_time)
    end = datetime.combine(date(2000, 1, 1), shift.end_time)
    if shift.is_night_shift or shift.end_time <= shift.start_time:
        end += timedelta(days=1)
    return int((end - start).total_seconds() // 60)


def _overtime(shift: Shift, worked_minutes: int) -> int:
    return max(0, worked_minutes - scheduled_minutes(shift))


def _late_and_early(
    shift: Shift,
    day: date,
    first_in: datetime | None,
    last_out: datetime | None,
    tz: tzinfo,
) -> tuple[int, int]:
    late_by = 0
    early_by = 0
    if first_in is not None:
        scheduled_in = _combine(day, shift.start_time, tz)
        lateness = int((first_in - scheduled_in).total_seconds() // 60)
        late_by = lateness if lateness > shift.grace_in_minutes else 0
    if last_out is not None:
        if shift.is_night_shift or shift.end_time <= shift.start_time:
            scheduled_out = _combine(day + timedelta(days=1), shift.end_time, tz)
        else:
            scheduled_out = _combine(day, shift.end_time, tz)
        earliness = int((scheduled_out - last_out).total_seconds() // 60)
        early_by = earliness if earliness > shift.grace_out_minutes else 0
    return late_by, early_by


_MARKED_BY_HR_NOTES = {
    RegularisationKind.MISSED_PUNCH: "Marked manually: punch time entered by HR",
    RegularisationKind.STATUS_CHANGE: "Marked manually by HR",
    RegularisationKind.ON_DUTY: "Marked manually by HR: on duty",
    RegularisationKind.WORK_FROM_HOME: "Marked manually by HR: work from home",
}

_REGULARISED_NOTES = {
    RegularisationKind.MISSED_PUNCH: "Missed punch approved",
    RegularisationKind.STATUS_CHANGE: "Attendance correction approved",
    RegularisationKind.ON_DUTY: "On duty (approved)",
    RegularisationKind.WORK_FROM_HOME: "Work from home (approved)",
}


def _regularised(inputs: DayInputs) -> ComputedDay:
    """The day as an approved regularisation says it was.

    The status is the approver's decision. The times are the corrected ones
    where the employee supplied them, and otherwise what the punches show, so a
    forgotten punch-out fixed to 18:30 keeps the real 09:32 punch-in, and the
    worked, late and early minutes follow from the pair.
    """
    day = inputs.attendance_date
    status = inputs.regularised_status
    assert status is not None
    _worked, punched_in, punched_out, _unpaired = _pair_punches(inputs.punches)
    first_in = inputs.regularised_first_in or punched_in
    last_out = inputs.regularised_last_out or punched_out

    worked = 0
    late_by = early_by = overtime = 0
    shift = inputs.shift
    if first_in is not None and last_out is not None and last_out > first_in:
        worked = int((last_out - first_in).total_seconds() // 60)
    if shift is not None and status in {AttendanceStatus.PRESENT, AttendanceStatus.HALF_DAY}:
        late_by, early_by = _late_and_early(shift, day, first_in, last_out, inputs.timezone)
        if status is AttendanceStatus.PRESENT:
            overtime = _overtime(shift, worked)

    kind = inputs.regularised_kind or RegularisationKind.STATUS_CHANGE
    return ComputedDay(
        attendance_date=day,
        status=status,
        payable_fraction=_payable_for(status),
        worked_minutes=worked,
        first_in=first_in,
        last_out=last_out,
        late_by_minutes=late_by,
        early_by_minutes=early_by,
        overtime_minutes=overtime,
        is_regularised=True,
        note=(_MARKED_BY_HR_NOTES if inputs.regularised_directly else _REGULARISED_NOTES)[kind],
    )


def _payable_for(status: AttendanceStatus) -> Decimal:
    return {
        AttendanceStatus.PRESENT: Decimal(1),
        AttendanceStatus.HOLIDAY: Decimal(1),
        AttendanceStatus.WEEK_OFF: Decimal(1),
        AttendanceStatus.ON_LEAVE: Decimal(1),
        AttendanceStatus.HALF_DAY: Decimal("0.5"),
        AttendanceStatus.ABSENT: Decimal(0),
        AttendanceStatus.LOP: Decimal(0),
        AttendanceStatus.NEEDS_REGULARISATION: Decimal(0),
    }[status]
