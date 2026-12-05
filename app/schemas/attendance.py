"""Attendance, shift, roster and work-location contracts (slice 02).

Money-adjacent figures (payable and LOP days) are `Decimal` and serialise as
strings, so the portal never sums halves in floating point.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.attendance import (
    AttendanceStatus,
    PunchDirection,
    PunchSource,
    RegularisationKind,
    RegularisationStatus,
)

# ── Punches ─────────────────────────────────────────────────────────────────


class PunchCreate(BaseModel):
    """A punch.

    Outside HR, `punched_at`, `source` and `device_id` are refused: a person
    recording their own attendance does so now, from the web or their phone.
    Accepting a back-dated "biometric" punch from an employee would make every
    punch in the table unfalsifiable in name only.
    """

    employee_id: uuid.UUID | None = Field(
        default=None,
        description="Omit to punch for yourself. Only HR may punch for someone else.",
    )
    punched_at: datetime | None = Field(default=None, description="HR only. Defaults to now.")
    direction: PunchDirection
    source: PunchSource | None = Field(
        default=None, description="Defaults to web, or mobile_geo when coordinates are sent."
    )
    device_id: str | None = Field(default=None, max_length=128)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    #: How accurate the browser or phone says the location is, in metres.
    #: Checked against the workspace's `location_accuracy_metres`.
    accuracy_metres: float | None = Field(default=None, ge=0, le=1_000_000)
    #: The phone flagged the location as coming from a mock-location (fake GPS)
    #: app. Such a punch is refused.
    is_mocked: bool = False
    #: A JPEG or PNG taken now, base64 (a data URL is fine). Where the workspace asks.
    photo: str | None = Field(default=None, max_length=900_000)

    @model_validator(mode="after")
    def _both_coordinates_or_neither(self) -> PunchCreate:
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("Send both latitude and longitude, or neither.")
        return self


class PunchRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    punched_at: datetime
    direction: PunchDirection
    source: PunchSource
    device_id: str | None
    outside_geofence: bool
    nearest_location_metres: int | None
    has_photo: bool = False
    #: Where the punch was made, when a location was shared: the coordinates,
    #: and the nearest work location's name at that moment.
    latitude: float | None = None
    longitude: float | None = None
    location_label: str | None = None
    #: The street address of the place, once it has been looked up.
    address: str | None = None


LocationMode = Literal["off", "optional", "required"]


class AttendanceSettings(BaseModel):
    """How the workspace records where people punch.

    - off: the punch screen does not ask for a location.
    - optional: it asks, and a punch without one is still recorded.
    - required: a punch from the web or the app must carry a location; HR,
      devices and imports are unaffected.

    Required by default (2026-11-12): a web or app punch with no location is
    one HR cannot check. A workspace that wants otherwise saves "optional".
    """

    location_mode: LocationMode = "required"
    #: off: no photo; optional: asked for; required: a self-service punch needs one.
    photo_mode: LocationMode = "off"
    #: How close the location must be (metres, as the browser or phone reports
    #: its accuracy) before a punch or a visit is accepted; the punch and visit
    #: buttons stay off until a fix this good arrives. None (the default): off,
    #: any location is accepted however rough (office desktops have no GPS and
    #: often report 100 m to a few km).
    location_accuracy_metres: int | None = Field(default=None, ge=10, le=5000)
    #: Every Nth late mark in a calendar month is a half day: the Nth, the 2Nth
    #: and so on, never the first. None: late marks cost nothing.
    late_marks_per_half_day: int | None = Field(default=None, ge=2, le=31)
    #: The first month the late-mark rule applies to, set by the server when the
    #: rule is switched on or its number changes. Earlier months are not changed.
    late_marks_rule_from: date | None = None
    #: How many corrections (a missed punch, corrected times or status) a person
    #: may ask for per calendar month. None: no limit. HR's own corrections and
    #: on-duty / work-from-home requests do not count.
    monthly_correction_limit: int | None = Field(default=None, ge=1, le=31)
    #: Email each person the absent and missed-punch days they still have to
    #: regularise (the "absent report"): when a new day joins the list, else weekly.
    absent_report_emails: bool = True


class WorkLocationPin(BaseModel):
    """A work location as a map shows it: where, and how far the geofence reaches."""

    name: str
    latitude: float
    longitude: float
    radius_metres: int


class AttendanceSettingsRead(AttendanceSettings):
    #: Active work locations, so the punch screen can draw them on its map.
    work_locations: list[WorkLocationPin] = Field(default_factory=list)


# ── Field visits ────────────────────────────────────────────────────────────

VisitSource = Literal["web", "mobile"]


class _VisitPoint(BaseModel):
    """Where the person is: always required for a visit, with its accuracy."""

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy_metres: float = Field(ge=0, le=1_000_000)
    source: VisitSource = "web"
    #: The phone flagged the location as coming from a mock-location (fake GPS) app.
    is_mocked: bool = False


class VisitStart(_VisitPoint):
    """Visit in: who or where. No selfie is asked for (2026-11-26)."""

    model_config = ConfigDict(extra="forbid")

    client_name: str = Field(min_length=1, max_length=160)
    #: Optional: a JPEG or PNG taken now, base64 (a data URL is fine). The
    #: screens no longer ask for one; an older app build may still send it.
    photo: str | None = Field(default=None, min_length=1, max_length=900_000)

    @field_validator("client_name")
    @classmethod
    def _named(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Say who or where you are visiting.")
        return cleaned


class VisitEnd(_VisitPoint):
    """Visit out: where the person is as they leave."""

    model_config = ConfigDict(extra="forbid")


class FieldVisitRead(BaseModel):
    id: uuid.UUID
    employee_id: uuid.UUID
    employee_code: str | None = None
    employee_name: str | None = None
    client_name: str
    started_at: datetime
    start_latitude: float
    start_longitude: float
    start_accuracy_metres: int | None
    start_source: str
    start_address: str | None = None
    has_photo: bool
    ended_at: datetime | None
    end_latitude: float | None
    end_longitude: float | None
    end_accuracy_metres: int | None
    end_source: str | None
    end_address: str | None = None
    #: Minutes from visit in to visit out; None while the visit is open.
    duration_minutes: int | None


class FieldVisitList(BaseModel):
    visits: list[FieldVisitRead]
    #: Visits in the list, and how many people made them.
    total: int
    people: int


class PunchImportRow(BaseModel):
    """One normalised row from a device export."""

    employee_code: str = Field(min_length=1, max_length=32)
    punched_at: datetime
    direction: PunchDirection
    device_id: str | None = Field(default=None, max_length=128)


class PunchImportRequest(BaseModel):
    rows: list[PunchImportRow] = Field(min_length=1, max_length=5000)


class PunchImportRowError(BaseModel):
    row: int = Field(description="1-based data row number (the header is row 0).")
    employee_code: str | None
    error: str


class PunchImportResult(BaseModel):
    imported: int
    duplicates: int = 0
    skipped_unknown_employee: list[str]
    errors: list[PunchImportRowError] = Field(default_factory=list)


# ── Computed days ───────────────────────────────────────────────────────────


class DayCorrection(BaseModel):
    """How a day came to say what it says, when it was not plain punches.

    `marked_manually` is HR setting the day themselves; otherwise HR (or the
    manager) approved the employee's request — a missed punch, say.
    """

    kind: RegularisationKind
    marked_manually: bool
    by_name: str | None = None
    reason: str
    decided_at: datetime | None = None


class AttendanceDayRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    attendance_date: date
    shift_id: uuid.UUID | None = None
    status: AttendanceStatus
    payable_fraction: Decimal
    worked_minutes: int
    first_in: datetime | None
    last_out: datetime | None
    late_by_minutes: int
    early_by_minutes: int
    overtime_minutes: int = 0
    is_regularised: bool
    #: A present day the late-mark rule turned into a half day.
    late_mark_half_day: bool = False
    computation_note: str | None
    #: Filled on the calendar's read (`/attendance/period`); None elsewhere.
    correction: DayCorrection | None = None


class RecomputeRequest(BaseModel):
    employee_ids: list[uuid.UUID] | None = None
    start: date
    end: date

    @model_validator(mode="after")
    def _ordered(self) -> RecomputeRequest:
        if self.end < self.start:
            raise ValueError("End date cannot be before start date.")
        if (self.end - self.start).days > 92:
            raise ValueError("Recompute at most 93 days at a time.")
        return self


class RecomputeResult(BaseModel):
    days_computed: int


class EmployeeAttendanceSummary(BaseModel):
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    payable_days: Decimal
    lop_days: Decimal
    present_days: int
    half_days: int
    absent_days: int
    on_leave_days: int
    late_count: int
    needs_regularisation: int
    days_computed: int = 0


class AttendanceSummaryResponse(BaseModel):
    """`is_locked` is on the response because it is the gate payroll reads."""

    period_start: date
    period_end: date
    is_locked: bool
    employees: list[EmployeeAttendanceSummary]


class ShiftBrief(BaseModel):
    """A shift as the person working it needs to see it."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    start_time: time
    end_time: time
    break_minutes: int
    grace_in_minutes: int
    is_night_shift: bool
    weekly_off_days: list[int]
    alternate_off_weeks: dict[str, list[int]] = Field(default_factory=dict)
    #: Single dates off or working whatever the pattern says.
    calendar_days: dict[date, Literal["off", "working"]] = Field(default_factory=dict)


class CalendarHoliday(BaseModel):
    holiday_date: date
    name: str
    #: An optional (restricted) holiday the person opted in to.
    is_optional: bool = False
    #: An unpaid holiday is still a day off, but loss of pay unless worked.
    is_paid: bool = True


class DayTag(StrEnum):
    """The calendar's eight day tags — see services/attendance/calendar_tags.py."""

    FULL_DAY = "full_day"
    PARTIAL = "partial"
    #: Absent, or a missed punch waiting to be regularised ("MSP").
    ABSENT = "absent"
    WEEK_OFF = "week_off"
    HOLIDAY = "holiday"
    OPTIONAL_HOLIDAY = "optional_holiday"
    APPROVED_LEAVE = "approved_leave"
    UNAPPROVED_LEAVE = "unapproved_leave"


class CalendarDayTag(BaseModel):
    """The colour a day wears on the calendar — see services/attendance/calendar_tags.py."""

    day: date
    tag: DayTag


class CalendarLeave(BaseModel):
    leave_date: date
    leave_type: str
    is_half_day: bool
    #: approved | pending
    status: str


class MyAttendancePeriod(BaseModel):
    """One person's days over a period, with the totals computed server-side.

    Also carries what a calendar needs for days that have no computed row yet —
    the holidays that apply to this person, their approved and pending leave,
    and the shift they are on — so the portal never guesses any of it.
    """

    period_start: date
    period_end: date
    is_locked: bool
    summary: EmployeeAttendanceSummary
    days: list[AttendanceDayRead]
    #: The workspace's local date, so "today" and "future" match the server.
    today: date
    date_of_joining: date | None = None
    #: Their last working day, once they have one: later days are not theirs to mark.
    date_of_exit: date | None = None
    shift_today: ShiftBrief | None = None
    #: Today's shift is the workspace default rather than an assignment.
    shift_today_is_default: bool = False
    #: No shift, roster or default applies — days cannot be judged.
    has_no_shift: bool = False
    shifts: list[ShiftBrief] = Field(default_factory=list)
    holidays: list[CalendarHoliday] = Field(default_factory=list)
    leaves: list[CalendarLeave] = Field(default_factory=list)
    #: One entry per day that has something to show; days left out are blank.
    day_tags: list[CalendarDayTag] = Field(default_factory=list)
    #: The workspace's monthly limit on correction requests (None: no limit),
    #: and how many this person has used in this period's month.
    corrections_limit: int | None = None
    corrections_used: int = 0


class TeamMemberToday(BaseModel):
    """One person's day so far, for a manager or HR."""

    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    designation: str | None = None
    #: in | out | not_in | on_leave | holiday | week_off | on_duty | work_from_home
    #: | no_punch_needed (listed as not punching, and has not punched today)
    state: str
    first_in: datetime | None = None
    last_punch_at: datetime | None = None
    last_direction: PunchDirection | None = None
    #: Where the last punch was made, if a location was shared.
    last_punch_location: str | None = None
    last_punch_outside: bool = False
    last_punch_latitude: float | None = None
    last_punch_longitude: float | None = None
    #: The street address where the last punch was made, once looked up.
    last_punch_address: str | None = None
    shift_name: str | None = None
    shift_start: time | None = None
    late_by_minutes: int = 0
    detail: str | None = None


class TeamToday(BaseModel):
    today: date
    members: list[TeamMemberToday]
    counts: dict[str, int]


class CorrectionAllowance(BaseModel):
    """How many corrections a person may still ask for in a month."""

    month: date
    #: The workspace's monthly limit; None means no limit.
    limit: int | None
    used: int
    remaining: int | None


class AttendanceExportRequest(BaseModel):
    """One attendance file: which data, which dates, whose.

    `employee_ids` narrows to the people ticked on screen; otherwise the
    company, project, department and location filters apply.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "in_out",
        "punches",
        "daily",
        "summary",
        # The old HRMS's own layouts (Excel only), for cross-checking.
        "in_out_activities",
        "monthly_summary",
        "ytd",
        # One row per field visit.
        "visits",
    ] = "in_out"
    start: date
    end: date
    file_type: Literal["xlsx", "csv"] = "xlsx"
    employee_ids: list[uuid.UUID] | None = Field(default=None, min_length=1, max_length=5000)
    legal_entity_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    location_id: uuid.UUID | None = None


# ── Regularisation ──────────────────────────────────────────────────────────

#: What a regularisation may ask for. Leave is requested as leave (it has a
#: balance); holiday and week-off come from the calendar and the shift.
REGULARISABLE_STATUSES = frozenset(
    {
        AttendanceStatus.PRESENT,
        AttendanceStatus.HALF_DAY,
        AttendanceStatus.ABSENT,
        AttendanceStatus.LOP,
    }
)


class RegularisationCreate(BaseModel):
    employee_id: uuid.UUID | None = None
    attendance_date: date
    kind: RegularisationKind = RegularisationKind.STATUS_CHANGE
    requested_status: AttendanceStatus = AttendanceStatus.PRESENT
    reason: str = Field(min_length=3, max_length=1000)
    requested_first_in: datetime | None = None
    requested_last_out: datetime | None = None

    @field_validator("requested_status")
    @classmethod
    def _regularisable(cls, value: AttendanceStatus) -> AttendanceStatus:
        if value not in REGULARISABLE_STATUSES:
            raise ValueError(
                "A regularisation can set present, half day, absent or loss of pay. "
                "Time off is requested as leave, which has a balance."
            )
        return value

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Give a reason.")
        return value.strip()


class RegularisationRangeCreate(BaseModel):
    """Several days at once, one regularisation per working day.

    On-duty or work-from-home for anyone; `status_change` is HR marking a
    stretch of days `requested_status` (present, half day, absent). HR may
    instead name the days picked on the calendar in `dates` — any days, not
    only a stretch.
    """

    employee_id: uuid.UUID | None = None
    kind: RegularisationKind
    start_date: date | None = None
    end_date: date | None = None
    dates: list[date] | None = Field(default=None, min_length=1, max_length=62)
    reason: str = Field(min_length=3, max_length=1000)
    requested_status: AttendanceStatus = AttendanceStatus.PRESENT

    @field_validator("requested_status")
    @classmethod
    def _regularisable(cls, value: AttendanceStatus) -> AttendanceStatus:
        if value not in REGULARISABLE_STATUSES:
            raise ValueError(
                "A regularisation can set present, half day, absent or loss of pay. "
                "Time off is requested as leave, which has a balance."
            )
        return value

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Give a reason.")
        return value.strip()

    @model_validator(mode="after")
    def _days(self) -> RegularisationRangeCreate:
        if self.dates:
            if self.kind is not RegularisationKind.STATUS_CHANGE:
                raise ValueError("Picked days can only be marked; ask for a range instead.")
            self.dates = sorted(set(self.dates))
            self.start_date, self.end_date = self.dates[0], self.dates[-1]
        elif self.start_date is None or self.end_date is None:
            raise ValueError("Give the first and last day, or pick the days.")
        return self


class RegularisationDecision(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _reason_on_reject(self) -> RegularisationDecision:
        if not self.approve and not (self.note or "").strip():
            raise ValueError("Say why the regularisation is rejected.")
        return self


class RegularisationBulkDecision(RegularisationDecision):
    """The same decision, and the same reason, for several requests."""

    #: Each one recomputes a day, so a long list is sent a part at a time.
    regularisation_ids: list[uuid.UUID] = Field(min_length=1, max_length=50)


class RegularisationOutcome(BaseModel):
    """What became of one request in a bulk decision."""

    id: uuid.UUID
    #: `advanced`: approved at this step, and now with the next approver.
    #: `failed`: left exactly as it was, for the reason in `detail`.
    outcome: Literal["approved", "rejected", "advanced", "failed"]
    detail: str | None = None


class RegularisationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    attendance_date: date
    kind: RegularisationKind = RegularisationKind.STATUS_CHANGE
    requested_status: AttendanceStatus
    requested_first_in: datetime | None = None
    requested_last_out: datetime | None = None
    reason: str
    status: RegularisationStatus
    decided_at: datetime | None
    decision_note: str | None = None
    created_at: datetime | None = None
    #: HR marked it themselves, rather than approving somebody's request.
    applied_directly: bool = False
    #: The approvers in order, each with its status; empty on older requests.
    approval_chain: list[dict] = []


class RegularisationQueueItem(RegularisationRead):
    """A pending request as the approver sees it."""

    employee_code: str
    employee_name: str
    current_status: AttendanceStatus | None
    current_note: str | None
    period_locked: bool


# ── Exceptions ──────────────────────────────────────────────────────────────


class AttendanceException(BaseModel):
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    attendance_date: date
    kind: str = Field(
        description="needs_regularisation | absent | late | early_out | outside_geofence"
    )
    status: AttendanceStatus | None
    late_by_minutes: int = 0
    early_by_minutes: int = 0
    detail: str
    #: None: not shown. A request waiting on somebody's manager is not HR's to see.
    has_pending_regularisation: bool | None = False


class AttendanceExceptionReport(BaseModel):
    period_start: date
    period_end: date
    employees_in_scope: int
    exceptions: list[AttendanceException]


# ── Locks ───────────────────────────────────────────────────────────────────


class LockRequest(BaseModel):
    period_start: date
    period_end: date

    @model_validator(mode="after")
    def _ordered(self) -> LockRequest:
        if self.period_end < self.period_start:
            raise ValueError("The period cannot end before it starts.")
        return self


class UnlockRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class LockRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    period_start: date
    period_end: date
    locked_at: datetime
    locked_by_user_id: uuid.UUID | None = None
    unlocked_at: datetime | None
    unlocked_by_user_id: uuid.UUID | None = None
    unlock_reason: str | None


# ── Shifts ──────────────────────────────────────────────────────────────────


def _check_weekdays(days: list[int]) -> list[int]:
    if any(d < 1 or d > 7 for d in days):
        raise ValueError("Weekly off days are ISO weekdays, 1 (Monday) to 7 (Sunday).")
    return sorted(set(days))


def _check_alternate_weeks(value: dict[str, list[int]]) -> dict[str, list[int]]:
    """`{"6": [2, 4]}`: ISO weekday to the weeks of the month it is off in."""
    cleaned: dict[str, list[int]] = {}
    for key, weeks in value.items():
        if str(key) not in {"1", "2", "3", "4", "5", "6", "7"}:
            raise ValueError("Alternate weekly offs are keyed by ISO weekday, 1 to 7.")
        if any(week < 1 or week > 5 for week in weeks):
            raise ValueError("Weeks of the month run from 1 to 5.")
        unique = sorted(set(weeks))
        if len(unique) == 5:
            raise ValueError(
                "Off in all five weeks is an every-week off. Tick it under weekly off days."
            )
        if unique:
            cleaned[str(key)] = unique
    return cleaned


#: What HR decided for one date on a shift's calendar.
CalendarDay = Literal["off", "working"]


class ShiftBase(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    start_time: time
    end_time: time
    break_minutes: int = Field(default=0, ge=0, le=600)
    grace_in_minutes: int = Field(default=0, ge=0, le=240)
    grace_out_minutes: int = Field(default=0, ge=0, le=240)
    half_day_threshold_minutes: int = Field(ge=0, le=1440)
    full_day_threshold_minutes: int = Field(ge=1, le=1440)
    is_night_shift: bool = False
    weekly_off_days: list[int] = Field(default_factory=list, max_length=7)
    #: Off only in some weeks: `{"6": [2, 4]}` is 2nd and 4th Saturday off.
    alternate_off_weeks: dict[str, list[int]] = Field(default_factory=dict, max_length=7)
    #: Single dates decided on the calendar, over the pattern above. Left out
    #: of an update, the calendar stays as it is.
    calendar_days: dict[date, CalendarDay] = Field(default_factory=dict, max_length=1500)
    #: A per-day differential for working this shift, paid by payroll.
    allowance_per_day: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    allowance_name: str | None = Field(default=None, max_length=128)
    #: The fewest people the shift needs on a working day, for the coverage view.
    min_headcount: int | None = Field(default=None, ge=1, le=100_000)
    #: The plant or site the shift runs at; only people based there work it.
    location_id: uuid.UUID | None = None
    #: The line or area within the site, for coverage by line.
    work_area: str | None = Field(default=None, max_length=80)
    #: Courses anyone working the shift must have completed and still hold.
    required_course_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)

    @field_validator("weekly_off_days")
    @classmethod
    def _weekdays(cls, value: list[int]) -> list[int]:
        return _check_weekdays(value)

    @field_validator("alternate_off_weeks")
    @classmethod
    def _alternate(cls, value: dict[str, list[int]]) -> dict[str, list[int]]:
        return _check_alternate_weeks(value)

    @model_validator(mode="after")
    def _consistent(self) -> ShiftBase:
        # A weekday off every week has nothing to alternate.
        self.alternate_off_weeks = {
            key: weeks
            for key, weeks in self.alternate_off_weeks.items()
            if int(key) not in self.weekly_off_days
        }
        if self.half_day_threshold_minutes >= self.full_day_threshold_minutes:
            raise ValueError("The half-day threshold must be below the full-day threshold.")
        if self.end_time <= self.start_time and not self.is_night_shift:
            raise ValueError(
                "This shift ends at or before it starts. Mark it as a night shift if it "
                "runs past midnight."
            )
        return self


class ShiftCreate(ShiftBase):
    code: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")


class ShiftUpdate(ShiftBase):
    active: bool = True


class ShiftRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    start_time: time
    end_time: time
    break_minutes: int
    grace_in_minutes: int
    grace_out_minutes: int
    half_day_threshold_minutes: int
    full_day_threshold_minutes: int
    is_night_shift: bool
    weekly_off_days: list[int]
    alternate_off_weeks: dict[str, list[int]] = Field(default_factory=dict)
    calendar_days: dict[date, CalendarDay] = Field(default_factory=dict)
    active: bool
    is_default: bool = False
    allowance_per_day: Decimal | None = None
    allowance_name: str | None = None
    min_headcount: int | None = None
    required_course_ids: list[uuid.UUID] = Field(default_factory=list)
    location_id: uuid.UUID | None = None
    work_area: str | None = None


class ProjectShiftSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Null: back to the company's work week from the date.
    shift_id: uuid.UUID | None = None
    effective_from: date


class ProjectShiftStep(BaseModel):
    """What a project's people work from a date, until the next step."""

    effective_from: date
    #: Null: the company's work week.
    shift_id: uuid.UUID | None


class ProjectShiftRead(BaseModel):
    project_id: uuid.UUID
    code: str
    name: str
    active: bool
    #: People on it who have not left.
    headcount: int
    #: Past, current and scheduled, the latest start first. Empty: never set,
    #: so its people follow their company's work week.
    steps: list[ProjectShiftStep] = Field(default_factory=list)


# ── Rosters ─────────────────────────────────────────────────────────────────


class RosterDayIn(BaseModel):
    day_index: int = Field(ge=0, le=365)
    #: Null means a week off on that day of the rotation.
    shift_id: uuid.UUID | None = None


class RosterBase(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=2000)
    cycle_days: int = Field(ge=1, le=366)
    days: list[RosterDayIn] = Field(min_length=1, max_length=366)

    @model_validator(mode="after")
    def _covers_cycle(self) -> RosterBase:
        indexes = [d.day_index for d in self.days]
        if len(indexes) != len(set(indexes)):
            raise ValueError("Each day of the rotation can appear only once.")
        if sorted(indexes) != list(range(self.cycle_days)):
            raise ValueError(
                f"Give exactly one entry for each of the {self.cycle_days} days of the "
                f"rotation (day 0 to day {self.cycle_days - 1}); a null shift is a week off."
            )
        return self


class RosterCreate(RosterBase):
    pass


class RosterUpdate(RosterBase):
    active: bool = True


class RosterDayRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    day_index: int
    shift_id: uuid.UUID | None


class RosterRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    description: str | None
    cycle_days: int
    active: bool
    days: list[RosterDayRead]


# ── Assignments ─────────────────────────────────────────────────────────────


class ShiftAssignmentCreate(BaseModel):
    employee_id: uuid.UUID
    shift_id: uuid.UUID
    effective_from: date
    effective_to: date | None = None

    @model_validator(mode="after")
    def _ordered(self) -> ShiftAssignmentCreate:
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("An assignment cannot end before it starts.")
        return self


class RosterAssignmentCreate(BaseModel):
    employee_id: uuid.UUID
    roster_id: uuid.UUID
    cycle_start_date: date
    effective_from: date
    effective_to: date | None = None

    @model_validator(mode="after")
    def _ordered(self) -> RosterAssignmentCreate:
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("An assignment cannot end before it starts.")
        return self


class AssignmentEnd(BaseModel):
    effective_to: date


class AssignmentRead(BaseModel):
    id: uuid.UUID
    kind: str = Field(description="shift | roster")
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    shift_id: uuid.UUID | None = None
    roster_id: uuid.UUID | None = None
    target_name: str
    cycle_start_date: date | None = None
    effective_from: date
    effective_to: date | None


# ── People who do not punch ─────────────────────────────────────────────────


class PunchExemptionCreate(BaseModel):
    """From a date, this person's working days are present without a punch."""

    model_config = ConfigDict(extra="forbid")

    employee_id: uuid.UUID
    effective_from: date
    #: The last day it applies. None: until ended.
    effective_to: date | None = None
    reason: str | None = Field(default=None, max_length=160)

    @field_validator("reason")
    @classmethod
    def _tidy(cls, value: str | None) -> str | None:
        cleaned = " ".join((value or "").split())
        return cleaned or None

    @model_validator(mode="after")
    def _ordered(self) -> PunchExemptionCreate:
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("The last day cannot be before the first day.")
        return self


class PunchExemptionEnd(BaseModel):
    """The last day the person is not asked to punch."""

    model_config = ConfigDict(extra="forbid")

    effective_to: date


class PunchExemptionRead(BaseModel):
    id: uuid.UUID
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    designation: str | None = None
    effective_from: date
    effective_to: date | None
    reason: str | None = None


class PunchExemptionList(BaseModel):
    today: date
    #: The earliest day a new one may start or an old one end after: the day
    #: after the last locked period. None: nothing is locked.
    first_open_day: date | None
    #: Where the add form starts: early enough to clear the days the absent
    #: report covers (last month while it is open, and this month).
    suggested_from: date
    rows: list[PunchExemptionRead]


# ── Work locations ──────────────────────────────────────────────────────────


class WorkLocationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    location_id: uuid.UUID | None = None
    latitude: Decimal = Field(ge=-90, le=90)
    longitude: Decimal = Field(ge=-180, le=180)
    radius_metres: int = Field(default=200, ge=10, le=50_000)


class WorkLocationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    location_id: uuid.UUID | None
    latitude: Decimal
    longitude: Decimal
    radius_metres: int
    active: bool


# ── Shift swaps ─────────────────────────────────────────────────────────────


class ShiftSwapCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    partner_employee_id: uuid.UUID
    swap_date: date
    reason: str = Field(min_length=3, max_length=1000)


class ShiftSwapResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accept: bool


class ShiftSwapDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: bool
    note: str | None = Field(default=None, max_length=1000)


# ── Kiosk ───────────────────────────────────────────────────────────────────


class KioskPinSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pin: str = Field(min_length=4, max_length=6, pattern=r"^\d+$")


class KioskPunchIn(BaseModel):
    """An employee code and PIN, or a badge alone."""

    model_config = ConfigDict(extra="forbid")

    employee_code: str | None = Field(default=None, min_length=1, max_length=32)
    pin: str | None = Field(default=None, min_length=4, max_length=6, pattern=r"^\d+$")
    #: The number a badge reader typed.
    badge: str | None = Field(default=None, min_length=4, max_length=64)
    #: A JPEG or PNG taken at the kiosk, base64, where the workspace asks for one.
    photo: str | None = Field(default=None, max_length=900_000)

    @model_validator(mode="after")
    def _one_way_in(self) -> KioskPunchIn:
        if self.badge:
            return self
        if not (self.employee_code and self.pin):
            raise ValueError("Give an employee code and PIN, or tap a badge.")
        return self
