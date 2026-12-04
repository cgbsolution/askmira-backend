"""Attendance, shifts and rosters (slice 02).

This module has to produce one defensible number: payable days per employee per
period. Everything else here is in service of that, because it is what payroll
prorates against and what an employee will dispute if it is wrong.

Invariants:

1. `AttendancePunch` is insert-only. There is no update or delete path in the
   service layer and none should be added. A punch is an observation — it
   happened. Corrections are `AttendanceRegularisation` records, which leave
   both the original observation and the correction visible.
2. `AttendanceDay` is derived, never authoritative. It can be recomputed from
   punches, leave and the holiday calendar at any time, and recomputation is
   idempotent.
3. A punch outside a geofence is stored and flagged, never rejected. An
   employee who cannot punch stops trying, and then the data is gone.
4. Payroll requires an `AttendancePeriodLock`. Assuming zero LOP silently
   overpays, which is worse than blocking the run.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy import (
    ARRAY,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDMixin


def week_of_month(day: date) -> int:
    """Which week of its month a date is in, by date: 1-7 is 1, 8-14 is 2, ...

    This is how Indian offices count "2nd and 4th Saturday": the 2nd Saturday
    is always the one on the 8th to the 14th, whatever weekday the month began.
    """
    return (day.day - 1) // 7 + 1


def shift_off_on(shift: object, day: date) -> bool:
    """Whether `day` is off on a shift: the date HR picked on its calendar, if
    they did, then every-week offs, then alternate weeks.

    The one rule for every module (attendance, leave counting, payroll's
    working days, swaps, coverage), so a date marked on the calendar is an off
    day, or a working day, everywhere at once.
    """
    picked = (getattr(shift, "calendar_days", None) or {}).get(day.isoformat())
    if picked is not None:
        return picked == "off"
    return pattern_off_on(shift, day)


def pattern_off_on(shift: object, day: date) -> bool:
    """Whether the shift's repeating pattern makes `day` off, its calendar aside."""
    weekday = day.isoweekday()
    if weekday in (getattr(shift, "weekly_off_days", None) or []):
        return True
    weeks = (getattr(shift, "alternate_off_weeks", None) or {}).get(str(weekday)) or []
    return week_of_month(day) in weeks


class PunchDirection(str, enum.Enum):
    IN = "in"
    OUT = "out"


class PunchSource(str, enum.Enum):
    BIOMETRIC = "biometric"
    MOBILE_GEO = "mobile_geo"
    WEB = "web"
    MANUAL = "manual"
    IMPORT = "import"
    #: A shared kiosk, with the person's employee code and PIN.
    KIOSK = "kiosk"


class AttendanceStatus(str, enum.Enum):
    PRESENT = "present"
    ABSENT = "absent"
    HALF_DAY = "half_day"
    WEEK_OFF = "week_off"
    HOLIDAY = "holiday"
    ON_LEAVE = "on_leave"
    # Absent *and* unpaid — this is the status payroll counts as loss of pay.
    LOP = "lop"
    # An unpaired punch, or a day a manager must look at. Never silently a
    # zero-hours absence.
    NEEDS_REGULARISATION = "needs_regularisation"


class RegularisationKind(str, enum.Enum):
    """What the employee is asking for. All four are decided the same way.

    - MISSED_PUNCH: they were there but a punch is missing; the corrected in
      and/or out time is applied on approval.
    - STATUS_CHANGE: the derived status is wrong (a half day that was a full one).
    - ON_DUTY: working away from the office — client site, travel, training.
    - WORK_FROM_HOME: working remotely. Both count as present once approved,
      and both may be requested ahead of time.
    """

    MISSED_PUNCH = "missed_punch"
    STATUS_CHANGE = "status_change"
    ON_DUTY = "on_duty"
    WORK_FROM_HOME = "work_from_home"


class RegularisationStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


# ── Shifts and rosters ──────────────────────────────────────────────────────


class Shift(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """A working pattern.

    `is_night_shift` is not cosmetic: when a shift spans midnight, punches
    after midnight belong to the previous day's attendance record. That single
    rule is the most common source of attendance bugs in this category of
    product.
    """

    __tablename__ = "shifts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code", name="uq_shifts_tenant_code"),
        Index(
            "uq_shifts_one_default",
            "tenant_id",
            unique=True,
            postgresql_where=text("is_default"),
        ),
    )

    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)

    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    break_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Grace before "late" or "early leaving" is recorded at all.
    grace_in_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    grace_out_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Worked-minute thresholds. Below half-day is absent; at or above full-day
    # is present; between the two is a half day.
    half_day_threshold_minutes: Mapped[int] = mapped_column(Integer, default=240, nullable=False)
    full_day_threshold_minutes: Mapped[int] = mapped_column(Integer, default=480, nullable=False)

    is_night_shift: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # ISO weekday numbers, Monday = 1 through Sunday = 7. Off every week.
    weekly_off_days: Mapped[list[int]] = mapped_column(ARRAY(Integer), default=list, nullable=False)
    #: Weekdays off only in some weeks of the month — the alternate-Saturday
    #: pattern. ISO weekday (as a string) to the week numbers it is off in,
    #: counted by date: days 1-7 are week 1, 8-14 week 2 and so on. So
    #: `{"6": [2, 4]}` is "2nd and 4th Saturday off". A weekday already in
    #: `weekly_off_days` is off every week whatever this says.
    alternate_off_weeks: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )

    #: Single dates HR decided on the shift's calendar, over the pattern above:
    #: `{"2026-12-08": "off", "2026-12-12": "working"}`. A shift with no
    #: pattern and only these is "28 working days this month": the off days are
    #: whichever ones were picked.
    calendar_days: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )

    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # The workspace's general shift: evaluates anyone with no shift or roster
    # assignment on a date. At most one per tenant (partial unique index).
    # Without it, an unassigned employee's days cannot be judged at all.
    is_default: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )

    # A per-day allowance for working this shift — a night or rotating-shift
    # differential. Paid by payroll for every present day on the shift in a
    # locked period. Null pays nothing.
    allowance_per_day: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    allowance_name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    #: The fewest people this shift needs on a working day, for the coverage
    #: view. Null: no minimum is set and coverage only counts.
    min_headcount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The plant or site the shift runs at. Set, only people based there may be
    #: rostered on it. Null: any location.
    location_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("locations.id", ondelete="SET NULL", name="fk_shifts_location_id"),
        nullable=True,
    )
    #: The line, cell or area within the site ("Line 2", "Packing"), so coverage
    #: can be read per line.
    work_area: Mapped[str | None] = mapped_column(String(80), nullable=True)
    #: Courses (Learning) anyone working this shift must hold, valid on the day.
    required_course_ids: Mapped[list] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )

    def is_off_on(self, day: date) -> bool:
        """Whether `day` is a weekly off on this shift, alternate weeks included."""
        return shift_off_on(self, day)

    def __repr__(self) -> str:
        return f"<Shift {self.code} {self.start_time}-{self.end_time}>"


class ShiftAssignment(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """Which shift an employee works, effective-dated.

    Historical attendance always evaluates against the shift in force on that
    day, never the current one.
    """

    __tablename__ = "shift_assignments"

    employee_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    shift_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("shifts.id", ondelete="RESTRICT"), nullable=False
    )

    effective_from: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)

    shift: Mapped[Shift] = relationship(lazy="selectin")


class ProjectShift(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """The shift everyone on a project works from a date, unless they have a
    shift or roster of their own.

    Its hours and off days are the project's: one client works six days,
    another alternate Saturdays. The row in force on a date is the latest one
    that has started; a null shift goes back to the company's work week. A row
    that has started is never edited, so past days keep the shift they had.
    """

    __tablename__ = "project_shifts"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "project_id", "effective_from", name="uq_project_shifts_project_from"
        ),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE", name="fk_project_shifts_project_id"),
        nullable=False,
        index=True,
    )
    shift_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("shifts.id", ondelete="RESTRICT", name="fk_project_shifts_shift_id"),
        nullable=True,
    )
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)

    shift: Mapped[Shift | None] = relationship(lazy="selectin")


class Roster(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """A rotating shift pattern, for manufacturing and multi-location clients."""

    __tablename__ = "rosters"
    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_rosters_tenant_name"),)

    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Length of one rotation, e.g. 7 for a weekly pattern, 21 for three weeks.
    cycle_days: Mapped[int] = mapped_column(Integer, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    days: Mapped[list[RosterDay]] = relationship(
        back_populates="roster", cascade="all, delete-orphan", lazy="selectin"
    )


class RosterDay(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """One day of a rotation. A null shift means a week off."""

    __tablename__ = "roster_days"
    __table_args__ = (
        UniqueConstraint("tenant_id", "roster_id", "day_index", name="uq_roster_day_index"),
    )

    roster_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("rosters.id", ondelete="CASCADE"), nullable=False
    )
    # Zero-based position in the cycle.
    day_index: Mapped[int] = mapped_column(Integer, nullable=False)
    shift_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("shifts.id", ondelete="RESTRICT"), nullable=True
    )

    roster: Mapped[Roster] = relationship(back_populates="days")
    shift: Mapped[Shift | None] = relationship(lazy="selectin")


class RosterAssignment(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """An employee on a rotation, anchored to the date the cycle starts."""

    __tablename__ = "roster_assignments"

    employee_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    roster_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("rosters.id", ondelete="RESTRICT"), nullable=False
    )
    cycle_start_date: Mapped[date] = mapped_column(Date, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)

    roster: Mapped[Roster] = relationship(lazy="selectin")


class PunchExemption(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """Someone who does not punch in and out, effective-dated.

    A director or an admin whose attendance is not tracked. On a working day
    with no punch they are present, not absent, so they are never asked to
    regularise it, never emailed the absent report and never lose pay for it.
    Holidays, week offs, leave and HR's own corrections apply as for anyone.

    Dated like a shift assignment, so a day keeps the rule it had: ending one
    leaves the days before its end present, and a locked month never moves.
    """

    __tablename__ = "punch_exemptions"

    employee_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE", name="fk_punch_exemptions_employee_id"),
        nullable=False,
        index=True,
    )
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    #: The last day it applies. Null: until ended.
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: Why, in HR's words ("Director", "Works from client site").
    reason: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL", name="fk_punch_exemptions_created_by"),
        nullable=True,
    )

    def covers(self, day: date) -> bool:
        if day < self.effective_from:
            return False
        return self.effective_to is None or day <= self.effective_to


# ── Geofencing ──────────────────────────────────────────────────────────────


class WorkLocation(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """A geofenced place of work.

    A mobile punch outside every assigned location's radius is stored and
    flagged, never rejected — see the module docstring.
    """

    __tablename__ = "work_locations"

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    location_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("locations.id", ondelete="SET NULL"), nullable=True
    )

    latitude: Mapped[float] = mapped_column(Numeric(10, 7), nullable=False)
    longitude: Mapped[float] = mapped_column(Numeric(10, 7), nullable=False)
    radius_metres: Mapped[int] = mapped_column(Integer, default=200, nullable=False)

    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


# ── Punches ─────────────────────────────────────────────────────────────────


class AttendancePunch(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """A raw punch. Insert-only.

    There is deliberately no `updated_by`, no soft-delete flag and no service
    method that mutates one. A punch is an observation of something that
    happened; changing it would make the derived attendance unexplainable.
    """

    __tablename__ = "attendance_punches"

    employee_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    punched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    direction: Mapped[PunchDirection] = mapped_column(
        Enum(PunchDirection, name="punch_direction"), nullable=False
    )
    source: Mapped[PunchSource] = mapped_column(
        Enum(PunchSource, name="punch_source"), nullable=False
    )

    device_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    latitude: Mapped[float | None] = mapped_column(Numeric(10, 7), nullable=True)
    longitude: Mapped[float | None] = mapped_column(Numeric(10, 7), nullable=True)

    # True when a mobile punch fell outside every assigned work location.
    # Stored, flagged, and left for HR to judge.
    outside_geofence: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    nearest_location_metres: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The nearest work location's name as it was when the punch was made, so
    # the record still reads "Bengaluru HQ" after that office is renamed.
    location_label: Mapped[str | None] = mapped_column(String(160), nullable=True)

    # Whatever the device or client sent, kept verbatim for dispute resolution.
    raw_payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    #: A photo taken at the punch, where the workspace asks for one. Private storage.
    photo_key: Mapped[str | None] = mapped_column(String(512), nullable=True)

    @property
    def has_photo(self) -> bool:
        return self.photo_key is not None

    def __repr__(self) -> str:
        return f"<AttendancePunch {self.direction.value} @ {self.punched_at}>"


# ── Derived daily result ────────────────────────────────────────────────────


class AttendanceDay(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """The computed result for one employee on one day.

    Derived from punches, leave and the holiday calendar. Recomputable at any
    time, and recomputation is idempotent — running it twice produces identical
    values.
    """

    __tablename__ = "attendance_days"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "employee_id", "attendance_date", name="uq_attendance_day_once"
        ),
    )

    employee_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    attendance_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)

    shift_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("shifts.id", ondelete="SET NULL"), nullable=True
    )

    first_in: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_out: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    worked_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    status: Mapped[AttendanceStatus] = mapped_column(
        Enum(AttendanceStatus, name="attendance_status"), nullable=False, index=True
    )
    # How much of a payable day this is: 1, 0.5 or 0. Payroll sums these.
    payable_fraction: Mapped[float] = mapped_column(Numeric(3, 2), default=0, nullable=False)

    late_by_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    early_by_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Worked beyond the shift's scheduled hours. Informational: nothing pays it
    # automatically, so an overtime policy stays a payroll decision.
    overtime_minutes: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )

    is_regularised: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    #: A present day turned into a half day by the workspace's late-mark rule
    #: (every Nth late mark in a month). Lets the rule undo it when the count
    #: moves — a correction to an earlier day, the rule switched off.
    late_mark_half_day: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # Why the computation landed where it did — shown to the employee, so it
    # has to be readable rather than a status code.
    computation_note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    def __repr__(self) -> str:
        return f"<AttendanceDay {self.attendance_date} {self.status.value}>"


class AttendanceRegularisation(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """A correction request against a computed day.

    The original punches stay untouched; an approved regularisation overrides
    the derived status and both remain visible.
    """

    __tablename__ = "attendance_regularisations"

    employee_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    attendance_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)

    kind: Mapped[RegularisationKind] = mapped_column(
        Enum(RegularisationKind, name="regularisation_kind"),
        default=RegularisationKind.STATUS_CHANGE,
        server_default=RegularisationKind.STATUS_CHANGE.name,
        nullable=False,
    )

    requested_status: Mapped[AttendanceStatus] = mapped_column(
        Enum(AttendanceStatus, name="attendance_status"), nullable=False
    )
    # Optional corrected times, when the employee is fixing a missed punch
    # rather than the whole day's status.
    requested_first_in: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    requested_last_out: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[RegularisationStatus] = mapped_column(
        Enum(RegularisationStatus, name="regularisation_status"),
        default=RegularisationStatus.PENDING,
        nullable=False,
        index=True,
    )

    approver_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: HR marked the day themselves (applied at once, nobody asked), rather
    #: than approving the employee's request. The calendar says "Marked manually".
    applied_directly: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    #: The approvers, in order, snapshotted from the tenant's rules when raised.
    #: Empty on requests raised before chains existed: the manager or HR decides.
    approval_chain: Mapped[list] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )


class AttendancePeriodLock(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """Attendance finalised for a period.

    Payroll requires this. Punches for a locked period are still accepted —
    people do forget — but they cannot change the computed days without an
    explicit unlock, which is audited.
    """

    __tablename__ = "attendance_period_locks"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "period_start", "period_end", name="uq_attendance_lock_period"
        ),
    )

    period_start: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    period_end: Mapped[date] = mapped_column(Date, nullable=False, index=True)

    locked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    locked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # An unlock does not delete the row — it records who reopened the period
    # and why, so the reopening is as visible as the lock.
    unlocked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    unlocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unlock_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    @property
    def is_active(self) -> bool:
        return self.unlocked_at is None


# ── Punch addresses ─────────────────────────────────────────────────────────


class PunchAddress(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """The street address of a place people punch from, looked up once.

    Keyed by the coordinates rounded to four decimals (about 11 metres), so
    the many punches made at one office share one lookup. Kept apart from the
    punch on purpose: a punch is insert-only, and the address of a place is
    not part of what was observed — it can be looked up again without
    touching a single punch.

    `address` is null when the lookup found nothing for the place; such a
    place is not asked about again.
    """

    __tablename__ = "punch_addresses"
    __table_args__ = (
        UniqueConstraint("tenant_id", "lat_key", "lng_key", name="uq_punch_address_place"),
    )

    lat_key: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    lng_key: Mapped[Decimal] = mapped_column(Numeric(8, 4), nullable=False)
    address: Mapped[str | None] = mapped_column(String(512), nullable=True)


# ── Field visits ────────────────────────────────────────────────────────────


class FieldVisit(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """One visit away from the office: a sales call, a client meeting, a site.

    Visit in records where and when the person arrived, who or what the place
    is; visit out records where and when they left.
    A location is always required, whatever the workspace's punch rule, and
    it must be as accurate as the workspace asks (`location_accuracy_metres`).

    A visit is not an attendance punch: it never changes a day's status or
    hours. A person has at most one open visit (enforced by a partial unique
    index). The only change after visit in is filling in the visit out.
    """

    __tablename__ = "field_visits"
    __table_args__ = (
        Index("ix_field_visits_tenant_employee_started", "tenant_id", "employee_id", "started_at"),
        Index(
            "uq_field_visits_one_open",
            "employee_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
    )

    employee_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("employees.id", ondelete="CASCADE"), nullable=False
    )
    #: Who or where: "Tata Motors, Pimpri", "Sharma Traders".
    client_name: Mapped[str] = mapped_column(String(160), nullable=False)

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    start_latitude: Mapped[Decimal] = mapped_column(Numeric(10, 7), nullable=False)
    start_longitude: Mapped[Decimal] = mapped_column(Numeric(10, 7), nullable=False)
    start_accuracy_metres: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: "web" or "mobile": where visit in was pressed.
    start_source: Mapped[str] = mapped_column(String(16), nullable=False)
    #: A photo at visit in, only where an older app build sent one (no longer
    #: asked for since 2026-11-26). Private storage.
    start_photo_key: Mapped[str | None] = mapped_column(String(512), nullable=True)

    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    end_latitude: Mapped[Decimal | None] = mapped_column(Numeric(10, 7), nullable=True)
    end_longitude: Mapped[Decimal | None] = mapped_column(Numeric(10, 7), nullable=True)
    end_accuracy_metres: Mapped[int | None] = mapped_column(Integer, nullable=True)
    end_source: Mapped[str | None] = mapped_column(String(16), nullable=True)

    @property
    def has_photo(self) -> bool:
        return self.start_photo_key is not None

    def __repr__(self) -> str:
        return f"<FieldVisit {self.client_name} @ {self.started_at}>"
