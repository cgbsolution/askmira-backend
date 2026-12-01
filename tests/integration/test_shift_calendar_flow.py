"""Off days decided on a shift's calendar.

HR marks single dates off, or working, over a shift's repeating pattern. A
shift with no pattern at all is "28 working days this month": its off days are
whichever dates were picked. Every module reads the one rule, so attendance,
leave counting and payroll's working days all follow; a date inside a locked
payroll period cannot be changed.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import (
    AttendanceDay,
    AttendancePeriodLock,
    AttendanceStatus,
    Shift,
    ShiftAssignment,
)
from app.models.audit import AuditLog
from app.models.employee import Employee
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.services.attendance import service as attendance_service
from app.services.leave import service as leave_service
from app.services.payroll import salary_days
from tests.integration.conftest import requires_db
from tests.integration.platform_support import bearer, client, make_person  # noqa: F401

pytestmark = requires_db

API = "/api/v1"
# April 2026: the 1st is a Wednesday, the 6th a Monday, the 11th a Saturday.
MONDAY = date(2026, 4, 6)
SATURDAY = date(2026, 4, 11)


def _body(**extra) -> dict:
    return {
        "name": "General",
        "start_time": "09:30",
        "end_time": "18:30",
        "half_day_threshold_minutes": 240,
        "full_day_threshold_minutes": 420,
        "weekly_off_days": [6, 7],
        **extra,
    }


async def _create(client: httpx.AsyncClient, hr: User, code: str, **extra) -> dict:  # noqa: F811
    made = await client.post(
        f"{API}/attendance/shifts", json={"code": code, **_body(**extra)}, headers=bearer(hr)
    )
    assert made.status_code == 201, made.text
    return made.json()


async def _put(client: httpx.AsyncClient, hr: User, shift_id: str, **extra):  # noqa: F811
    return await client.put(
        f"{API}/attendance/shifts/{shift_id}", json=_body(**extra), headers=bearer(hr)
    )


async def _statuses(session: AsyncSession, employee: Employee) -> dict[date, AttendanceStatus]:
    rows = await session.scalars(
        select(AttendanceDay).where(AttendanceDay.employee_id == employee.id)
    )
    return {row.attendance_date: row.status for row in rows.all()}


async def test_a_date_on_the_calendar_wins_over_the_pattern_everywhere(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    employee: Employee,
) -> None:
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Hari HR")
    # The Monday is off; the Saturday, off every week, is worked.
    shift = await _create(
        client,
        hr,
        "CAL",
        calendar_days={MONDAY.isoformat(): "off", SATURDAY.isoformat(): "working"},
    )
    assert shift["calendar_days"] == {
        MONDAY.isoformat(): "off",
        SATURDAY.isoformat(): "working",
    }

    await attendance_service.recompute_range(
        session, hr, employee_ids=[employee.id], start=MONDAY, end=SATURDAY
    )
    days = await _statuses(session, employee)
    assert days[MONDAY] is AttendanceStatus.WEEK_OFF
    assert days[MONDAY + timedelta(days=1)] is AttendanceStatus.ABSENT
    assert days[SATURDAY] is AttendanceStatus.ABSENT

    # Leave counting: Monday costs nothing, Saturday costs a day.
    is_off = await leave_service._weekly_off_check(session, hr, employee.id, MONDAY, SATURDAY)
    assert is_off(MONDAY) and not is_off(SATURDAY)

    # Payroll's working days: 22 in April 2026 on a five-day week; one picked
    # off and one picked working leave 22, and the days themselves moved.
    resolver = await attendance_service.ShiftResolver.load(
        session, hr, [employee.id], date(2026, 4, 1), date(2026, 4, 30)
    )
    month = [date(2026, 4, n) for n in range(1, 31)]
    worked = [d for d in month if not resolver.resolve(employee.id, d).is_off(d)]
    assert len(worked) == 22
    assert MONDAY not in worked and SATURDAY in worked


async def test_a_shift_with_no_pattern_takes_its_off_days_from_the_calendar_alone(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    employee: Employee,
) -> None:
    """The "28 working days in the month" team: two off days, picked by date."""
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Hari HR")
    await _create(client, hr, "GEN")  # the workspace default, five days
    picked = {"2026-04-09": "off", "2026-04-23": "off"}
    shift = await _create(client, hr, "D28", weekly_off_days=[], calendar_days=picked)
    session.add(
        ShiftAssignment(
            tenant_id=tenant.id,
            employee_id=employee.id,
            shift_id=shift["id"],
            effective_from=date(2026, 4, 1),
        )
    )
    await session.commit()

    resolver = await attendance_service.ShiftResolver.load(
        session, hr, [employee.id], date(2026, 4, 1), date(2026, 4, 30)
    )
    april = (date(2026, 4, 1), date(2026, 4, 30))
    days = salary_days.salary_days(
        "working_days",
        period_start=april[0],
        period_end=april[1],
        window=april,
        lop_days=Decimal(0),
        is_off=lambda day: resolver.resolve(employee.id, day).is_off(day),
    )
    assert days.working_days == Decimal(28)


async def test_an_update_keeps_the_calendar_unless_it_is_sent(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
) -> None:
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Hari HR")
    today = await attendance_service.local_today(session, hr)
    future = today + timedelta(days=40)
    while future.isoweekday() != 3:  # a Wednesday, a working day
        future += timedelta(days=1)
    shift = await _create(client, hr, "KEEP", calendar_days={future.isoformat(): "off"})

    # An older client that knows nothing of calendars does not clear one.
    kept = await _put(client, hr, shift["id"], name="Renamed")
    assert kept.status_code == 200, kept.text
    assert kept.json()["calendar_days"] == {future.isoformat(): "off"}

    # A future date that only repeats the pattern is not stored.
    same = await _put(
        client, hr, shift["id"], weekly_off_days=[3], calendar_days={future.isoformat(): "off"}
    )
    assert same.json()["calendar_days"] == {}
    cleared = await _put(client, hr, shift["id"], calendar_days={})
    assert cleared.json()["calendar_days"] == {}

    # Letters, a wrong choice or a date that does not exist are refused.
    for bad in ({"2026-02-30": "off"}, {future.isoformat(): "maybe"}, {"soon": "off"}):
        refused = await _put(client, hr, shift["id"], calendar_days=bad)
        assert refused.status_code == 422, refused.text

    row = (
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.entity_type == "shift", AuditLog.summary.like("Updated shift KEEP%"))
            .order_by(AuditLog.created_at)
        )
    ).first()
    assert row.changes["before"]["calendar_days"] == {future.isoformat(): "off"}


async def test_a_past_date_is_kept_when_the_pattern_changes_later(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
) -> None:
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Hari HR")
    picked = {SATURDAY.isoformat(): "off"}
    shift = await _create(client, hr, "PAST", weekly_off_days=[7], calendar_days=picked)
    # Saturdays become off every week, then stop being off again: the Saturday
    # HR picked in April is still off, as it was when it was worked out.
    await _put(client, hr, shift["id"], weekly_off_days=[6, 7], calendar_days=picked)
    back = await _put(client, hr, shift["id"], weekly_off_days=[7], calendar_days=picked)
    assert back.json()["calendar_days"] == picked


async def test_a_date_in_a_locked_period_cannot_be_changed(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
) -> None:
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Hari HR")
    staff = await make_person(session, tenant, role=UserRole.EMPLOYEE, name="Sunil Staff")
    locked_off = {"2026-04-09": "off"}
    shift = await _create(client, hr, "LOCK", calendar_days=locked_off)
    session.add(
        AttendancePeriodLock(
            tenant_id=tenant.id,
            period_start=date(2026, 4, 1),
            period_end=date(2026, 4, 30),
            locked_by_user_id=hr.id,
            locked_at=datetime.now(UTC),
        )
    )
    await session.commit()

    for calendar in ({}, {"2026-04-09": "off", "2026-04-10": "off"}):
        refused = await _put(client, hr, shift["id"], calendar_days=calendar)
        assert refused.status_code == 409, refused.text
        assert "locked attendance period" in refused.json()["detail"]
    stored = await session.scalar(
        select(Shift).where(Shift.id == shift["id"]).execution_options(populate_existing=True)
    )
    assert stored.calendar_days == locked_off

    # The same calendar, or a date in an open month, still saves.
    open_month = await _put(
        client, hr, shift["id"], calendar_days={**locked_off, "2026-05-07": "off"}
    )
    assert open_month.status_code == 200, open_month.text
    # Only HR decides it.
    assert (await _put(client, staff, shift["id"], calendar_days={})).status_code == 403


@pytest.mark.parametrize("night", [False, True])
def test_the_rule_reads_the_calendar_first(night: bool) -> None:
    shift = Shift(
        code="X",
        name="X",
        start_time=time(9),
        end_time=time(18),
        is_night_shift=night,
        weekly_off_days=[7],
        alternate_off_weeks={"6": [2]},
        calendar_days={"2026-04-11": "working", "2026-04-13": "off"},
    )
    assert not shift.is_off_on(date(2026, 4, 11))  # 2nd Saturday, picked as working
    assert shift.is_off_on(date(2026, 4, 12))  # Sunday
    assert shift.is_off_on(date(2026, 4, 13))  # a Monday, picked as off
    assert not shift.is_off_on(date(2026, 4, 18))  # 3rd Saturday
