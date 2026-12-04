"""HR marking a day as leave from the attendance calendar.

Like HR's Full day / Half day / Absent marks it is the decision: approved at
once, taken from the person's balance, the day recomputed, audited, the person
told. The rules a request is held to still hold: a balance, a working day, no
other leave on it, an open payroll period. HR's latest decision about a day
wins, so leave HR marks after an Absent mark replaces it, and a later mark
replaces the leave. Leave a manager approves still leaves HR's mark standing
(test_waiting_requests_are_the_managers.py).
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
    AttendancePeriodLock,
    AttendanceRegularisation,
    AttendanceStatus,
    RegularisationStatus,
)
from app.models.audit import AuditAction, AuditLog
from app.models.employee import Employee, EmploymentStatus
from app.models.leave import (
    LeaveBalance,
    LeavePolicy,
    LeaveRequest,
    LeaveRequestStatus,
    LeaveType,
)
from app.models.notifications import Notification
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.schemas.attendance import ShiftCreate
from app.schemas.leave import LeaveRequestCreate
from app.services.attendance import service as attendance_service
from app.services.attendance import setup as attendance_setup
from app.services.leave import service as leave_service
from tests.integration.conftest import requires_db

pytestmark = requires_db


def _past_wednesday() -> date:
    today = datetime.now(UTC).date()
    return today - timedelta(days=today.weekday() + 14) + timedelta(days=2)


async def _setup(session: AsyncSession, tenant: Tenant, hr_user: User, quota: int = 12):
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
    leave = LeaveType(tenant_id=tenant.id, name="Leave", code="LV", allows_half_day=True)
    session.add(leave)
    await session.flush()
    session.add(
        LeavePolicy(
            tenant_id=tenant.id,
            leave_type_id=leave.id,
            name="Leave - everyone",
            annual_quota_days=Decimal(quota),
            accrual_frequency="annual",
            min_notice_days=7,
            effective_from=date(2020, 1, 1),
        )
    )
    await session.commit()
    await session.refresh(leave)
    return leave


async def _login(session: AsyncSession, tenant: Tenant, employee: Employee) -> User:
    login = User(
        tenant_id=tenant.id,
        email="anita.leave@acme.test",
        password_hash="x",
        full_name="Anita Sharma",
        role=UserRole.EMPLOYEE,
        is_active=True,
        employee_id=employee.id,
    )
    session.add(login)
    await session.commit()
    await session.refresh(login)
    return login


def _payload(leave: LeaveType, employee: Employee, day: date, **extra) -> LeaveRequestCreate:
    return LeaveRequestCreate(
        leave_type_id=leave.id,
        start_date=day,
        end_date=day,
        reason="Leave marked by HR",
        employee_id=employee.id,
        **extra,
    )


async def _status(session: AsyncSession, employee: Employee, day: date) -> AttendanceStatus | None:
    row = await session.scalar(
        select(AttendanceDay).where(
            AttendanceDay.employee_id == employee.id, AttendanceDay.attendance_date == day
        )
    )
    return row.status if row else None


async def _used(session: AsyncSession, employee: Employee, leave: LeaveType, year: int) -> Decimal:
    row = await session.scalar(
        select(LeaveBalance).where(
            LeaveBalance.employee_id == employee.id,
            LeaveBalance.leave_type_id == leave.id,
            LeaveBalance.year == year,
        )
    )
    return Decimal(str(row.used)) if row else Decimal(0)


async def test_hr_marks_a_past_day_as_leave_approved_at_once(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
) -> None:
    leave = await _setup(session, tenant, hr_user)
    login = await _login(session, tenant, employee)
    day = _past_wednesday()

    marked = await leave_service.mark(session, hr_user, _payload(leave, employee, day))

    assert marked.status is LeaveRequestStatus.APPROVED
    assert marked.total_days == Decimal(1)
    assert marked.approval_chain[0].decided_by_name == "Priya Ramesh"
    assert marked.decision_note == "Marked by HR: Leave marked by HR"
    assert await _used(session, employee, leave, day.year) == Decimal(1)
    assert await _status(session, employee, day) is AttendanceStatus.ON_LEAVE

    audit = (
        await session.scalars(
            select(AuditLog).where(
                AuditLog.entity_type == "leave_request", AuditLog.entity_id == marked.id
            )
        )
    ).all()
    assert len(audit) == 1
    assert audit[0].action is AuditAction.CREATE
    assert audit[0].changes["marked_by_hr"] is True
    told = (
        await session.scalars(
            select(Notification).where(
                Notification.recipient_user_id == login.id,
                Notification.event_key == "leave.marked",
            )
        )
    ).all()
    assert told and "Priya Ramesh" in told[0].rendered_body


async def test_a_half_day_takes_half_a_day(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
) -> None:
    leave = await _setup(session, tenant, hr_user)
    day = _past_wednesday()
    marked = await leave_service.mark(
        session,
        hr_user,
        _payload(leave, employee, day, is_half_day=True, half_day_session="second_half"),
    )
    assert marked.total_days == Decimal("0.5")
    assert await _used(session, employee, leave, day.year) == Decimal("0.5")
    assert await _status(session, employee, day) is AttendanceStatus.ON_LEAVE


async def test_leave_replaces_an_earlier_absent_mark_and_a_later_mark_replaces_the_leave(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
) -> None:
    """HR's latest decision about a day wins, whether a mark or leave."""
    leave = await _setup(session, tenant, hr_user)
    day = _past_wednesday()
    await attendance_service.raise_regularisation(
        session,
        hr_user,
        employee_id=employee.id,
        attendance_date=day,
        requested_status=AttendanceStatus.ABSENT,
        reason="Marked absent by HR",
    )
    assert await _status(session, employee, day) is AttendanceStatus.ABSENT

    marked = await leave_service.mark(session, hr_user, _payload(leave, employee, day))
    assert await _status(session, employee, day) is AttendanceStatus.ON_LEAVE

    await attendance_service.raise_regularisation(
        session,
        hr_user,
        employee_id=employee.id,
        attendance_date=day,
        requested_status=AttendanceStatus.PRESENT,
        reason="Was in the office after all",
    )
    assert await _status(session, employee, day) is AttendanceStatus.PRESENT

    # Cancelling the leave gives the day back to the marks and the balance back.
    await leave_service.cancel(session, hr_user, marked.id)
    assert await _used(session, employee, leave, day.year) == Decimal(0)
    assert await _status(session, employee, day) is AttendanceStatus.PRESENT


async def test_a_correction_waiting_on_the_day_is_closed(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
) -> None:
    leave = await _setup(session, tenant, hr_user)
    login = await _login(session, tenant, employee)
    day = _past_wednesday()
    asked = await attendance_service.raise_regularisation(
        session,
        login,
        employee_id=employee.id,
        attendance_date=day,
        requested_status=AttendanceStatus.PRESENT,
        reason="Forgot to punch",
    )
    assert asked.status is RegularisationStatus.PENDING

    await leave_service.mark(session, hr_user, _payload(leave, employee, day))

    closed = await session.get(AttendanceRegularisation, asked.id)
    assert closed is not None
    await session.refresh(closed)
    assert closed.status is RegularisationStatus.CANCELLED
    assert closed.decision_note == "HR changed this day directly: marked as Leave"
    assert await _status(session, employee, day) is AttendanceStatus.ON_LEAVE


async def test_no_balance_left_is_refused_and_names_the_person(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
) -> None:
    leave = await _setup(session, tenant, hr_user, quota=1)
    day = _past_wednesday()
    await leave_service.mark(session, hr_user, _payload(leave, employee, day))

    with pytest.raises(HTTPException) as refused:
        await leave_service.mark(
            session, hr_user, _payload(leave, employee, day + timedelta(days=1))
        )
    assert refused.value.status_code == 422
    assert "Anita" in refused.value.detail and "no balance" in refused.value.detail
    assert await _used(session, employee, leave, day.year) == Decimal(1)


async def test_a_pending_request_on_the_day_is_refused_not_decided(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
) -> None:
    """A request waiting with the manager is the manager's; HR's mark does not decide it."""
    leave = await _setup(session, tenant, hr_user)
    login = await _login(session, tenant, employee)
    ahead = datetime.now(UTC).date() + timedelta(days=30)
    while ahead.weekday() >= 5:
        ahead += timedelta(days=1)
    asked = await leave_service.apply(
        session,
        login,
        LeaveRequestCreate(leave_type_id=leave.id, start_date=ahead, end_date=ahead),
    )
    assert asked.status is LeaveRequestStatus.PENDING

    with pytest.raises(HTTPException) as refused:
        await leave_service.mark(session, hr_user, _payload(leave, employee, ahead))
    assert refused.value.status_code == 422
    assert "waiting with their manager" in refused.value.detail
    pending = await session.get(LeaveRequest, asked.id)
    assert pending is not None and pending.status is LeaveRequestStatus.PENDING


async def test_a_day_ahead_needs_no_notice_from_hr(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
) -> None:
    """The policy asks for 7 days' notice; HR is the one it is given to."""
    leave = await _setup(session, tenant, hr_user)
    tomorrow = datetime.now(UTC).date() + timedelta(days=1)
    while tomorrow.weekday() >= 5:
        tomorrow += timedelta(days=1)
    preview = await leave_service.preview(
        session, hr_user, _payload(leave, employee, tomorrow), by_hr=True
    )
    assert preview.allowed, preview.problems
    assert preview.approvers == []
    marked = await leave_service.mark(session, hr_user, _payload(leave, employee, tomorrow))
    assert marked.status is LeaveRequestStatus.APPROVED


async def test_a_week_off_is_not_a_leave_day(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
) -> None:
    leave = await _setup(session, tenant, hr_user)
    saturday = _past_wednesday() + timedelta(days=3)
    with pytest.raises(HTTPException) as refused:
        await leave_service.mark(session, hr_user, _payload(leave, employee, saturday))
    assert refused.value.status_code == 422
    assert "weekly offs or holidays" in refused.value.detail


async def test_a_locked_period_is_refused_and_nothing_is_taken(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
) -> None:
    leave = await _setup(session, tenant, hr_user)
    day = _past_wednesday()
    session.add(
        AttendancePeriodLock(
            tenant_id=tenant.id,
            period_start=day - timedelta(days=2),
            period_end=day + timedelta(days=4),
            locked_by_user_id=hr_user.id,
            locked_at=datetime.now(UTC),
        )
    )
    await session.commit()
    payload = _payload(leave, employee, day)

    with pytest.raises(HTTPException) as refused:
        await leave_service.mark(session, hr_user, payload)
    assert refused.value.status_code == 409
    assert "locked for payroll" in refused.value.detail
    await session.rollback()
    assert await session.scalar(select(func.count()).select_from(LeaveRequest)) == 0
    taken = await session.scalar(select(func.sum(LeaveBalance.used)))
    assert taken is None or taken == Decimal(0)


async def test_an_employee_cannot_mark_leave(
    session: AsyncSession, tenant: Tenant, hr_user: User, employee: Employee
) -> None:
    leave = await _setup(session, tenant, hr_user)
    login = await _login(session, tenant, employee)
    with pytest.raises(HTTPException) as refused:
        await leave_service.mark(session, login, _payload(leave, employee, _past_wednesday()))
    assert refused.value.status_code == 403


async def test_hr_with_a_manager_requests_its_own_leave_instead(
    session: AsyncSession,
    tenant: Tenant,
    hr_user: User,
    employee: Employee,
) -> None:
    leave = await _setup(session, tenant, hr_user)
    me = Employee(
        tenant_id=tenant.id,
        employee_code="HR001",
        first_name="Priya",
        last_name="Ramesh",
        work_email="hr.self@acme.test",
        legal_entity_id=employee.legal_entity_id,
        location_id=employee.location_id,
        manager_id=employee.id,
        status=EmploymentStatus.ACTIVE,
        date_of_joining=employee.date_of_joining,
    )
    session.add(me)
    await session.flush()
    hr_user.employee_id = me.id
    await session.commit()

    with pytest.raises(HTTPException) as refused:
        await leave_service.mark(
            session,
            hr_user,
            LeaveRequestCreate(
                leave_type_id=leave.id, start_date=_past_wednesday(), end_date=_past_wednesday()
            ),
        )
    assert refused.value.status_code == 403
    assert "goes to your manager" in refused.value.detail


async def test_another_tenants_hr_cannot_mark_leave(
    session: AsyncSession,
    tenant: Tenant,
    hr_user: User,
    other_hr_user: User,
    employee: Employee,
) -> None:
    leave = await _setup(session, tenant, hr_user)
    with pytest.raises(HTTPException) as refused:
        await leave_service.mark(
            session, other_hr_user, _payload(leave, employee, _past_wednesday())
        )
    assert refused.value.status_code in (403, 404)
    assert await session.scalar(select(func.count()).select_from(LeaveRequest)) == 0
