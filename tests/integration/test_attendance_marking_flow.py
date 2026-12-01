"""HR marking someone's days present, half day or absent, one day or a stretch at once.

The admin's correction is the decision: applied at once, audited, the day
recomputed. A stretch skips week offs, holidays, approved leave and days
already recorded that way. A request waiting on a marked day is closed, since
HR has decided the day; requests on other days are left alone.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import (
    AttendanceDay,
    AttendancePeriodLock,
    AttendanceRegularisation,
    AttendanceStatus,
    RegularisationKind,
    RegularisationStatus,
)
from app.models.audit import AuditAction, AuditLog
from app.models.employee import Employee
from app.models.notifications import Notification
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.schemas.attendance import RegularisationRangeCreate, ShiftCreate
from app.services.attendance import service as attendance_service
from app.services.attendance import setup as attendance_setup
from tests.integration.conftest import requires_db

pytestmark = requires_db


async def _general_shift(session: AsyncSession, hr_user: User) -> None:
    await attendance_setup.create_shift(
        session,
        hr_user,
        ShiftCreate(
            code="GEN",
            name="General",
            start_time=time(9, 30),
            end_time=time(18, 30),
            break_minutes=60,
            half_day_threshold_minutes=240,
            full_day_threshold_minutes=420,
            weekly_off_days=[6, 7],
        ),
    )


def _past_monday():
    today = datetime.now(UTC).date()
    monday = today - timedelta(days=today.weekday() + 14)
    return monday


async def _status(session: AsyncSession, employee: Employee, day) -> AttendanceStatus | None:
    row = await session.scalar(
        select(AttendanceDay).where(
            AttendanceDay.employee_id == employee.id, AttendanceDay.attendance_date == day
        )
    )
    return row.status if row else None


@pytest.mark.asyncio
async def test_hr_marks_a_week_present_and_the_weekend_is_left_alone(
    session: AsyncSession, hr_user: User, employee: Employee
):
    await _general_shift(session, hr_user)
    monday = _past_monday()
    # Tuesday is already present: it is left as it is.
    await attendance_service.raise_regularisation(
        session,
        hr_user,
        employee_id=employee.id,
        attendance_date=monday + timedelta(days=1),
        requested_status=AttendanceStatus.PRESENT,
        reason="Was in the office",
    )

    created = await attendance_service.raise_regularisation_range(
        session,
        hr_user,
        employee_id=employee.id,
        start=monday,
        end=monday + timedelta(days=6),
        kind=RegularisationKind.STATUS_CHANGE,
        requested_status=AttendanceStatus.PRESENT,
        reason="Marked present by HR",
    )

    assert sorted(row.attendance_date.weekday() for row in created) == [0, 2, 3, 4]
    assert all(row.status is RegularisationStatus.APPROVED for row in created)
    assert all(row.approver_user_id == hr_user.id for row in created)
    for offset in range(5):
        assert await _status(session, employee, monday + timedelta(days=offset)) is (
            AttendanceStatus.PRESENT
        )
    for offset in (5, 6):
        assert await _status(session, employee, monday + timedelta(days=offset)) is not (
            AttendanceStatus.PRESENT
        )
    applied = (
        await session.scalars(
            select(AuditLog).where(
                AuditLog.entity_type == "attendance_regularisation",
                AuditLog.action == AuditAction.APPROVE,
            )
        )
    ).all()
    assert len(applied) == 5  # Tuesday's single correction and the four in the range


@pytest.mark.asyncio
async def test_hr_marks_a_half_day(session: AsyncSession, hr_user: User, employee: Employee):
    await _general_shift(session, hr_user)
    wednesday = _past_monday() + timedelta(days=2)
    created = await attendance_service.raise_regularisation_range(
        session,
        hr_user,
        employee_id=employee.id,
        start=wednesday,
        end=wednesday,
        kind=RegularisationKind.STATUS_CHANGE,
        requested_status=AttendanceStatus.HALF_DAY,
        reason="Left after lunch",
    )
    assert len(created) == 1
    assert await _status(session, employee, wednesday) is AttendanceStatus.HALF_DAY


@pytest.mark.asyncio
async def test_an_employee_cannot_mark_a_range(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
):
    await _general_shift(session, hr_user)
    login = User(
        tenant_id=tenant.id,
        email="anita.marks@acme.test",
        password_hash="x",
        full_name="Anita Sharma",
        role=UserRole.EMPLOYEE,
        is_active=True,
        employee_id=employee.id,
    )
    session.add(login)
    await session.commit()
    monday = _past_monday()
    with pytest.raises(HTTPException) as refused:
        await attendance_service.raise_regularisation_range(
            session,
            login,
            employee_id=employee.id,
            start=monday,
            end=monday + timedelta(days=4),
            kind=RegularisationKind.STATUS_CHANGE,
            requested_status=AttendanceStatus.PRESENT,
            reason="All present",
        )
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_days_ahead_are_not_marked(session: AsyncSession, hr_user: User, employee: Employee):
    await _general_shift(session, hr_user)
    today = datetime.now(UTC).date()
    with pytest.raises(HTTPException) as refused:
        await attendance_service.raise_regularisation_range(
            session,
            hr_user,
            employee_id=employee.id,
            start=today,
            end=today + timedelta(days=3),
            kind=RegularisationKind.STATUS_CHANGE,
            requested_status=AttendanceStatus.PRESENT,
            reason="Will be present",
        )
    assert refused.value.status_code == 422


async def _own_login(session: AsyncSession, tenant: Tenant, employee: Employee) -> User:
    login = User(
        tenant_id=tenant.id,
        email="anita.pending@acme.test",
        password_hash="x",
        full_name="Anita Sharma",
        role=UserRole.EMPLOYEE,
        is_active=True,
        employee_id=employee.id,
    )
    session.add(login)
    await session.commit()
    return login


async def _ask(session: AsyncSession, login: User, day) -> AttendanceRegularisation:
    asked = await attendance_service.raise_regularisation(
        session,
        login,
        employee_id=login.employee_id,
        attendance_date=day,
        requested_status=AttendanceStatus.PRESENT,
        reason="Forgot to punch",
    )
    assert asked.status is RegularisationStatus.PENDING
    return asked


async def _mark(
    session: AsyncSession,
    hr_user: User,
    employee: Employee,
    days: list,
    status: AttendanceStatus = AttendanceStatus.PRESENT,
) -> list[AttendanceRegularisation]:
    """The calendar's "Select several days", as the portal sends it."""
    payload = RegularisationRangeCreate(
        employee_id=employee.id,
        kind=RegularisationKind.STATUS_CHANGE,
        dates=days,
        requested_status=status,
        reason="Marked by HR",
    )
    return await attendance_service.raise_regularisation_range(
        session,
        hr_user,
        employee_id=employee.id,
        start=payload.start_date,
        end=payload.end_date,
        kind=payload.kind,
        requested_status=payload.requested_status,
        reason=payload.reason,
        days=payload.dates,
    )


@pytest.mark.asyncio
async def test_a_request_on_a_day_hr_did_not_pick_neither_blocks_nor_changes(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
):
    """Picked Mon, Tue and Fri, with a request waiting on the Wednesday between them."""
    await _general_shift(session, hr_user)
    login = await _own_login(session, tenant, employee)
    monday = _past_monday()
    wednesday = monday + timedelta(days=2)
    asked = await _ask(session, login, wednesday)

    picked = [monday, monday + timedelta(days=1), monday + timedelta(days=4)]
    created = await _mark(session, hr_user, employee, picked)

    assert sorted(row.attendance_date for row in created) == picked
    for day in picked:
        assert await _status(session, employee, day) is AttendanceStatus.PRESENT
    await session.refresh(asked)
    assert asked.status is RegularisationStatus.PENDING
    assert await _status(session, employee, wednesday) is not AttendanceStatus.PRESENT


@pytest.mark.parametrize("several", [True, False], ids=["several-days", "one-day"])
@pytest.mark.asyncio
async def test_hr_marking_a_day_closes_the_request_waiting_on_it(
    session: AsyncSession,
    tenant: Tenant,
    hr_user: User,
    employee: Employee,
    several: bool,
):
    """HR's mark is the decision: applied, and nobody can approve the request over it."""
    await _general_shift(session, hr_user)
    login = await _own_login(session, tenant, employee)
    thursday = _past_monday() + timedelta(days=3)
    asked = await _ask(session, login, thursday)

    if several:
        (marked,) = await _mark(session, hr_user, employee, [thursday], AttendanceStatus.HALF_DAY)
    else:
        marked = await attendance_service.raise_regularisation(
            session,
            hr_user,
            employee_id=employee.id,
            attendance_date=thursday,
            requested_status=AttendanceStatus.HALF_DAY,
            reason="Marked by HR",
        )

    assert marked.status is RegularisationStatus.APPROVED
    assert marked.applied_directly is True
    assert await _status(session, employee, thursday) is AttendanceStatus.HALF_DAY

    # Closed, not rejected: it says who and why, and gives the correction back.
    await session.refresh(asked)
    assert asked.status is RegularisationStatus.CANCELLED
    assert asked.approver_user_id == hr_user.id
    assert asked.decided_at is not None
    assert asked.decision_note == "HR changed this day directly: Marked by HR"
    assert await attendance_service.corrections_used(session, login, employee.id, thursday) == 0

    # Nobody can approve it afterwards and overwrite what HR decided.
    with pytest.raises(HTTPException) as refused:
        await attendance_service.decide_regularisation(session, hr_user, asked.id, approve=True)
    assert refused.value.status_code == 409
    assert await _status(session, employee, thursday) is AttendanceStatus.HALF_DAY

    closed = (
        await session.scalars(
            select(AuditLog).where(
                AuditLog.entity_type == "attendance_regularisation",
                AuditLog.entity_id == asked.id,
                AuditLog.action == AuditAction.UPDATE,
            )
        )
    ).all()
    assert len(closed) == 1
    assert closed[0].actor_user_id == hr_user.id
    told = (
        await session.scalars(
            select(Notification).where(
                Notification.recipient_user_id == login.id,
                Notification.event_key == "attendance.regularisation.decided",
            )
        )
    ).all()
    assert told
    assert all(
        "closed" in row.rendered_body and "Marked by HR" in row.rendered_body for row in told
    )


@pytest.mark.asyncio
async def test_marking_a_day_as_it_already_stands_still_settles_its_request(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
):
    """HR confirms Absent: the request to make it present must not be left to approve."""
    await _general_shift(session, hr_user)
    login = await _own_login(session, tenant, employee)
    monday = _past_monday()
    tuesday = monday + timedelta(days=1)
    await _mark(session, hr_user, employee, [monday, tuesday], AttendanceStatus.ABSENT)
    asked = await _ask(session, login, tuesday)

    created = await _mark(session, hr_user, employee, [monday, tuesday], AttendanceStatus.ABSENT)

    # Monday, already absent with nothing waiting, is skipped as before.
    assert [row.attendance_date for row in created] == [tuesday]
    await session.refresh(asked)
    assert asked.status is RegularisationStatus.CANCELLED
    assert await _status(session, employee, tuesday) is AttendanceStatus.ABSENT


@pytest.mark.asyncio
async def test_a_locked_month_refuses_the_mark_and_keeps_the_request(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
):
    await _general_shift(session, hr_user)
    login = await _own_login(session, tenant, employee)
    monday = _past_monday()
    asked = await _ask(session, login, monday)
    session.add(
        AttendancePeriodLock(
            tenant_id=tenant.id,
            period_start=monday,
            period_end=monday + timedelta(days=6),
            locked_by_user_id=hr_user.id,
            locked_at=datetime.now(UTC),
        )
    )
    await session.commit()

    with pytest.raises(HTTPException) as refused:
        await _mark(session, hr_user, employee, [monday])
    assert refused.value.status_code == 409
    assert "locked for payroll" in refused.value.detail
    await session.rollback()
    await session.refresh(asked)
    assert asked.status is RegularisationStatus.PENDING


@pytest.mark.asyncio
async def test_an_employee_still_withdraws_before_asking_again(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
):
    """Only HR's own change settles a waiting request; a second request does not."""
    await _general_shift(session, hr_user)
    login = await _own_login(session, tenant, employee)
    monday = _past_monday()
    asked = await _ask(session, login, monday)
    with pytest.raises(HTTPException) as refused:
        await _ask(session, login, monday)
    assert refused.value.status_code == 409
    assert "Withdraw it first" in refused.value.detail
    await session.refresh(asked)
    assert asked.status is RegularisationStatus.PENDING


@pytest.mark.asyncio
async def test_a_day_says_whether_hr_marked_it_or_approved_a_request(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
):
    """HR marking a day shows "Marked manually"; an approved missed punch says so."""
    from app.services.attendance import review

    await _general_shift(session, hr_user)
    monday = _past_monday()

    # HR marks Monday a half day themselves.
    marked = await attendance_service.raise_regularisation(
        session,
        hr_user,
        employee_id=employee.id,
        attendance_date=monday,
        requested_status=AttendanceStatus.HALF_DAY,
        reason="Marked half day manually by HR",
    )
    assert marked.applied_directly is True

    # The employee asks for a missed punch on Tuesday, and HR approves it.
    login = User(
        tenant_id=tenant.id,
        email="anita.punch@acme.test",
        password_hash="x",
        full_name="Anita Sharma",
        role=UserRole.EMPLOYEE,
        is_active=True,
        employee_id=employee.id,
    )
    session.add(login)
    await session.commit()
    tuesday = monday + timedelta(days=1)
    asked = await attendance_service.raise_regularisation(
        session,
        login,
        employee_id=employee.id,
        attendance_date=tuesday,
        kind=RegularisationKind.MISSED_PUNCH,
        requested_status=AttendanceStatus.PRESENT,
        requested_first_in=datetime.combine(tuesday, time(4, 0), tzinfo=UTC),
        requested_last_out=datetime.combine(tuesday, time(13, 0), tzinfo=UTC),
        reason="Forgot to punch",
    )
    assert asked.applied_directly is False
    await attendance_service.decide_regularisation(session, hr_user, asked.id, approve=True)

    period = await review.my_period(
        session, hr_user, employee_id=employee.id, start=monday, end=tuesday
    )
    by_date = {day.attendance_date: day for day in period.days}

    monday_read = by_date[monday]
    assert monday_read.status is AttendanceStatus.HALF_DAY
    assert monday_read.computation_note == "Marked manually by HR"
    assert monday_read.correction is not None
    assert monday_read.correction.marked_manually is True
    assert monday_read.correction.by_name == hr_user.full_name
    assert monday_read.correction.reason == "Marked half day manually by HR"

    tuesday_read = by_date[tuesday]
    assert tuesday_read.status is AttendanceStatus.PRESENT
    assert tuesday_read.computation_note == "Missed punch approved"
    assert tuesday_read.correction is not None
    assert tuesday_read.correction.marked_manually is False
    assert tuesday_read.correction.kind is RegularisationKind.MISSED_PUNCH


@pytest.mark.asyncio
async def test_marking_a_day_again_shows_the_latest_mark(
    session: AsyncSession, hr_user: User, employee: Employee
):
    await _general_shift(session, hr_user)
    from app.services.attendance import review

    wednesday = _past_monday() + timedelta(days=2)
    for status, why in (
        (AttendanceStatus.HALF_DAY, "Left early"),
        (AttendanceStatus.PRESENT, "Was here all day after all"),
    ):
        await attendance_service.raise_regularisation(
            session,
            hr_user,
            employee_id=employee.id,
            attendance_date=wednesday,
            requested_status=status,
            reason=why,
        )
    period = await review.my_period(
        session, hr_user, employee_id=employee.id, start=wednesday, end=wednesday
    )
    (day,) = period.days
    assert day.status is AttendanceStatus.PRESENT
    assert day.payable_fraction == 1
    assert day.correction is not None and day.correction.reason == "Was here all day after all"
