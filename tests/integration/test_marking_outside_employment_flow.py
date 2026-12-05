"""Attendance and leave are only marked inside someone's employment.

Attendance is computed from joining to the last working day, nothing outside
it. A mark on a day after the exit (or before joining) used to be accepted,
reported as "marked as absent", and then change nothing: the calendar stayed
blank. Found on live 2026-12-05 (an exited ArtBox employee, 11 Nov 2026, two
years after their exit). Such a mark is now refused with the reason, before
anything is written.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import (
    AttendanceDay,
    AttendanceRegularisation,
    AttendanceStatus,
    RegularisationKind,
)
from app.models.employee import Employee, EmploymentStatus
from app.models.leave import LeavePolicy, LeaveType
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.attendance import DayTag, ShiftCreate
from app.schemas.leave import LeaveRequestCreate
from app.services.attendance import review
from app.services.attendance import service as attendance_service
from app.services.attendance import setup as attendance_setup
from app.services.leave import service as leave_service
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


def _past_monday() -> date:
    today = datetime.now(UTC).date()
    return today - timedelta(days=today.weekday() + 14)


async def _leaves(session: AsyncSession, employee: Employee, last_day: date) -> None:
    employee.status = EmploymentStatus.EXITED
    employee.date_of_exit = last_day
    await session.commit()


async def _reload(session: AsyncSession, *rows: object) -> None:
    """A refusal rolls the session back, which expires what the test still holds."""
    for row in rows:
        await session.refresh(row)


async def _status(session: AsyncSession, employee: Employee, day: date) -> AttendanceStatus | None:
    row = await session.scalar(
        select(AttendanceDay).where(
            AttendanceDay.employee_id == employee.id, AttendanceDay.attendance_date == day
        )
    )
    return row.status if row else None


async def _corrections(session: AsyncSession, employee: Employee) -> int:
    return await session.scalar(
        select(func.count())
        .select_from(AttendanceRegularisation)
        .where(AttendanceRegularisation.employee_id == employee.id)
    )


@pytest.mark.asyncio
async def test_a_day_after_the_last_working_day_is_refused_not_reported_as_marked(
    session: AsyncSession, hr_user: User, employee: Employee
):
    await _general_shift(session, hr_user)
    monday = _past_monday()
    last_day = monday - timedelta(days=3)  # the Friday before
    await _leaves(session, employee, last_day)

    with pytest.raises(HTTPException) as refused:
        await attendance_service.raise_regularisation(
            session,
            hr_user,
            employee_id=employee.id,
            attendance_date=monday,
            requested_status=AttendanceStatus.ABSENT,
            reason="Absent",
        )
    assert refused.value.status_code == 422
    assert f"last working day was {last_day:%d %b %Y}" in refused.value.detail
    await session.rollback()
    await _reload(session, hr_user, employee)
    assert await _corrections(session, employee) == 0
    assert await _status(session, employee, monday) is None

    # Their last working day itself is still theirs, and the mark shows.
    marked = await attendance_service.raise_regularisation(
        session,
        hr_user,
        employee_id=employee.id,
        attendance_date=last_day,
        requested_status=AttendanceStatus.ABSENT,
        reason="Did not come on the last day",
    )
    assert marked.applied_directly is True
    assert await _status(session, employee, last_day) is AttendanceStatus.ABSENT


@pytest.mark.asyncio
async def test_several_days_reaching_past_the_exit_are_refused_as_a_whole(
    session: AsyncSession, hr_user: User, employee: Employee
):
    await _general_shift(session, hr_user)
    monday = _past_monday()
    last_day = monday - timedelta(days=3)
    await _leaves(session, employee, last_day)

    with pytest.raises(HTTPException) as refused:
        await attendance_service.raise_regularisation_range(
            session,
            hr_user,
            employee_id=employee.id,
            start=last_day,
            end=monday,
            kind=RegularisationKind.STATUS_CHANGE,
            requested_status=AttendanceStatus.ABSENT,
            reason="Absent",
            days=[last_day, monday],
        )
    assert refused.value.status_code == 422
    await session.rollback()
    await _reload(session, hr_user, employee)
    # Not even the day inside employment was written: nothing half-done.
    assert await _corrections(session, employee) == 0


@pytest.mark.asyncio
async def test_a_day_before_joining_is_refused(
    session: AsyncSession, hr_user: User, employee: Employee
):
    await _general_shift(session, hr_user)
    monday = _past_monday()
    employee.date_of_joining = monday
    await session.commit()

    friday_before = monday - timedelta(days=3)
    with pytest.raises(HTTPException) as refused:
        await attendance_service.raise_regularisation(
            session,
            hr_user,
            employee_id=employee.id,
            attendance_date=friday_before,
            requested_status=AttendanceStatus.PRESENT,
            reason="Was here",
        )
    assert refused.value.status_code == 422
    assert f"joined on {monday:%d %b %Y}" in refused.value.detail
    await session.rollback()
    await _reload(session, hr_user, employee)
    assert await _corrections(session, employee) == 0


@pytest.mark.asyncio
async def test_somebody_not_joined_yet_has_no_attendance_to_mark(
    session: AsyncSession, hr_user: User, employee: Employee
):
    await _general_shift(session, hr_user)
    employee.status = EmploymentStatus.PRE_JOINING
    await session.commit()
    with pytest.raises(HTTPException) as refused:
        await attendance_service.raise_regularisation(
            session,
            hr_user,
            employee_id=employee.id,
            attendance_date=_past_monday(),
            requested_status=AttendanceStatus.PRESENT,
            reason="Was here",
        )
    assert refused.value.status_code == 422
    assert "has not joined yet" in refused.value.detail


@pytest.mark.asyncio
async def test_the_calendar_knows_the_last_working_day_and_tags_nothing_after_it(
    session: AsyncSession, hr_user: User, employee: Employee
):
    await _general_shift(session, hr_user)
    monday = _past_monday()
    last_day = monday + timedelta(days=2)  # Wednesday
    await _leaves(session, employee, last_day)

    period = await review.my_period(
        session, hr_user, employee_id=employee.id, start=monday, end=monday + timedelta(days=6)
    )
    assert period.date_of_exit == last_day
    tags = {entry.day: entry.tag for entry in period.day_tags}
    # The weekend after the exit is not their week off any more.
    assert monday + timedelta(days=5) not in tags
    assert monday + timedelta(days=6) not in tags
    assert all(day <= last_day for day in tags)
    assert all(tag is not DayTag.WEEK_OFF for tag in tags.values())


@pytest.mark.asyncio
async def test_leave_cannot_run_past_the_last_working_day(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
):
    """Somebody serving notice: leave after their last day would take balance and mark nothing."""
    await _general_shift(session, hr_user)
    leave = LeaveType(tenant_id=tenant.id, name="Leave", code="LV", allows_half_day=True)
    session.add(leave)
    await session.flush()
    session.add(
        LeavePolicy(
            tenant_id=tenant.id,
            leave_type_id=leave.id,
            name="Leave - everyone",
            annual_quota_days=Decimal(12),
            accrual_frequency="annual",
            effective_from=date(2020, 1, 1),
        )
    )
    monday = _past_monday()
    employee.status = EmploymentStatus.ON_NOTICE
    employee.date_of_exit = monday + timedelta(days=1)
    await session.commit()

    after = LeaveRequestCreate(
        leave_type_id=leave.id,
        start_date=monday + timedelta(days=2),
        end_date=monday + timedelta(days=2),
        reason="Leave",
        employee_id=employee.id,
    )
    preview = await leave_service.preview(session, hr_user, after, by_hr=True)
    assert preview.allowed is False
    assert any("last working day" in problem for problem in preview.problems)
    with pytest.raises(HTTPException) as refused:
        await leave_service.mark(session, hr_user, after)
    assert refused.value.status_code == 422
    await session.rollback()
    await _reload(session, hr_user, employee)

    # Up to the last working day it is still allowed.
    within = after.model_copy(
        update={"start_date": monday + timedelta(days=1), "end_date": monday + timedelta(days=1)}
    )
    assert (await leave_service.preview(session, hr_user, within, by_hr=True)).allowed is True
