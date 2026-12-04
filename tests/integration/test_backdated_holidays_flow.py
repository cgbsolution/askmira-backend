"""Back-dated holidays.

A state holiday declared late, or one HR forgot to enter, is added for a day
already over. It may be added, moved or removed while that day is still open
for payroll: not in an attendance period locked for payroll, and not in a
month whose payroll is approved for the company it covers. The people it
covers have that day's attendance worked out again in the same transaction,
so the next payroll pays it as a holiday. Every tenant gets this; nothing is
switched on per workspace.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import AttendanceDay, AttendancePeriodLock, AttendanceStatus
from app.models.audit import AuditLog
from app.models.leave import Holiday
from app.models.org import LegalEntity, Location
from app.models.payroll import PayrollRun, PayrollRunStatus, PayrollRunType
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.services.attendance import service as attendance_service
from app.services.leave import service as leave_service
from tests.integration.conftest import requires_db
from tests.integration.platform_support import bearer, client  # noqa: F401
from tests.integration.test_attendance_w9_flow import _general_shift
from tests.integration.test_project_holiday_calendars_flow import _person

pytestmark = requires_db

API = "/api/v1"
#: A Monday. The days before it are over; the real clock is later still, so
#: attendance judges them.
TODAY = date(2026, 6, 15)
WEDNESDAY = date(2026, 6, 10)
THURSDAY = date(2026, 6, 11)
NEXT_WEEK = TODAY + timedelta(days=7)


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leave_service, "local_today", lambda: TODAY)


async def _statuses(session: AsyncSession, people: list[User], on: date) -> list[AttendanceStatus]:
    ids = [person.employee_id for person in people]
    # Columns, not objects: read afresh what the API wrote through its own session.
    rows = {
        employee_id: day_status
        for employee_id, day_status in (
            await session.execute(
                select(AttendanceDay.employee_id, AttendanceDay.status).where(
                    AttendanceDay.attendance_date == on,
                    AttendanceDay.employee_id.in_(ids),
                )
            )
        ).all()
    }
    return [rows.get(employee_id) for employee_id in ids]


async def _worked_out(session: AsyncSession, hr: User, people: list[User], *days: date) -> None:
    for day in days:
        await attendance_service.recompute_range(
            session, hr, employee_ids=[p.employee_id for p in people], start=day, end=day
        )


async def _add(client: httpx.AsyncClient, hr: User, name: str, on: date, **extra):  # noqa: F811
    return await client.post(
        f"{API}/leave/holidays",
        json={"name": name, "holiday_date": on.isoformat(), **extra},
        headers=bearer(hr),
    )


async def test_a_back_dated_holiday_marks_the_day_for_the_people_it_covers(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    legal_entity: LegalEntity,
    location: Location,
) -> None:
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    await _general_shift(session, hr)
    bengaluru = await _person(session, tenant, "Bina", entity=legal_entity, location=location)
    elsewhere = await _person(session, tenant, "Ishan", entity=legal_entity)
    await _worked_out(session, hr, [bengaluru, elsewhere], WEDNESDAY, THURSDAY)
    assert await _statuses(session, [bengaluru, elsewhere], WEDNESDAY) == [
        AttendanceStatus.ABSENT,
        AttendanceStatus.ABSENT,
    ]

    # A Karnataka holiday, declared after the day: only the Bengaluru office's.
    added = await _add(client, hr, "Late state holiday", WEDNESDAY, state_code="KA")
    assert added.status_code == 201, added.text
    assert added.json()["attendance_recomputed_for"] == 1
    assert await _statuses(session, [bengaluru, elsewhere], WEDNESDAY) == [
        AttendanceStatus.HOLIDAY,
        AttendanceStatus.ABSENT,
    ]
    record = (
        await session.scalars(
            select(AuditLog).where(
                AuditLog.entity_type == "holiday", AuditLog.summary.like("Added holiday%")
            )
        )
    ).one()
    assert record.changes["attendance_recomputed_for"] == 1

    # Moved to Thursday: Wednesday is a working day again, Thursday the holiday.
    moved = await client.patch(
        f"{API}/leave/holidays/{added.json()['id']}",
        json={"holiday_date": THURSDAY.isoformat()},
        headers=bearer(hr),
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["attendance_recomputed_for"] == 1
    assert await _statuses(session, [bengaluru], WEDNESDAY) == [AttendanceStatus.ABSENT]
    assert await _statuses(session, [bengaluru], THURSDAY) == [AttendanceStatus.HOLIDAY]

    # Made national: everybody's Thursday, HR's own included.
    national = await client.patch(
        f"{API}/leave/holidays/{added.json()['id']}",
        json={"scope": "national"},
        headers=bearer(hr),
    )
    assert national.status_code == 200, national.text
    assert national.json()["attendance_recomputed_for"] == 3
    assert await _statuses(session, [bengaluru, elsewhere], THURSDAY) == [
        AttendanceStatus.HOLIDAY,
        AttendanceStatus.HOLIDAY,
    ]

    # Removed: Thursday is a working day again for both.
    removed = await client.delete(f"{API}/leave/holidays/{added.json()['id']}", headers=bearer(hr))
    assert removed.status_code == 204, removed.text
    assert await _statuses(session, [bengaluru, elsewhere], THURSDAY) == [
        AttendanceStatus.ABSENT,
        AttendanceStatus.ABSENT,
    ]
    gone = (
        await session.scalars(
            select(AuditLog).where(
                AuditLog.entity_type == "holiday", AuditLog.summary.like("Removed holiday%")
            )
        )
    ).one()
    assert gone.changes["attendance_recomputed_for"] == 3
    assert gone.changes["name"] == "Late state holiday"


async def test_a_future_or_optional_holiday_reworks_nobody(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    legal_entity: LegalEntity,
    location: Location,
) -> None:
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    await _general_shift(session, hr)
    person = await _person(session, tenant, "Bina", entity=legal_entity, location=location)
    await _worked_out(session, hr, [person], WEDNESDAY)

    ahead = await _add(client, hr, "Ahead", NEXT_WEEK)
    assert ahead.status_code == 201, ahead.text
    assert ahead.json()["attendance_recomputed_for"] is None

    # Nobody has chosen a new optional holiday, so nobody's day changes.
    optional = await _add(client, hr, "Floating", WEDNESDAY, is_optional=True)
    assert optional.status_code == 201, optional.text
    assert optional.json()["attendance_recomputed_for"] == 0
    assert await _statuses(session, [person], WEDNESDAY) == [AttendanceStatus.ABSENT]


async def test_a_day_locked_for_payroll_is_final(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    legal_entity: LegalEntity,
    location: Location,
) -> None:
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    await _general_shift(session, hr)
    person = await _person(session, tenant, "Bina", entity=legal_entity, location=location)
    await _worked_out(session, hr, [person], WEDNESDAY)
    # A holiday entered in time, before May was locked.
    may_day = Holiday(tenant_id=tenant.id, name="May Day", holiday_date=date(2026, 5, 1), year=2026)
    session.add(may_day)
    await session.flush()
    may_day_id = may_day.id
    session.add(
        AttendancePeriodLock(
            tenant_id=tenant.id,
            period_start=date(2026, 5, 1),
            period_end=date(2026, 5, 31),
            locked_by_user_id=hr.id,
            locked_at=datetime.now(UTC),
        )
    )
    await session.commit()

    refused = await _add(client, hr, "Late", date(2026, 5, 20))
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert "20 May 2026" in detail and "locked for payroll" in detail
    assert "Periods & payroll lock" in detail

    # Neither changed, moved into the locked month, nor removed.
    edit = await client.patch(
        f"{API}/leave/holidays/{may_day_id}", json={"name": "Labour Day"}, headers=bearer(hr)
    )
    assert edit.status_code == 409, edit.text
    removal = await client.delete(f"{API}/leave/holidays/{may_day_id}", headers=bearer(hr))
    assert removal.status_code == 409, removal.text
    june = await _add(client, hr, "June", WEDNESDAY)
    assert june.status_code == 201, june.text
    into_may = await client.patch(
        f"{API}/leave/holidays/{june.json()['id']}",
        json={"holiday_date": "2026-05-22"},
        headers=bearer(hr),
    )
    assert into_may.status_code == 409, into_may.text
    assert "moved there" in into_may.json()["detail"]
    # The refused move changed nothing: Wednesday is still the holiday.
    assert await _statuses(session, [person], WEDNESDAY) == [AttendanceStatus.HOLIDAY]

    # HR's list says which can no longer change, for the row actions.
    listed = await client.get(f"{API}/leave/holidays?year=2026&scope=all", headers=bearer(hr))
    assert {row["name"]: row["locked"] for row in listed.json()} == {
        "May Day": True,
        "June": False,
    }
    spans = (await client.get(f"{API}/leave/holiday-locks", headers=bearer(hr))).json()
    assert spans == [
        {
            "start": "2026-05-01",
            "end": "2026-05-31",
            "legal_entity_id": None,
            "reason": "Locked for payroll",
        }
    ]

    # Unlocked (audited, elsewhere): May is open again.
    lock = await session.scalar(select(AttendancePeriodLock))
    lock.unlocked_at = datetime.now(UTC)
    await session.commit()
    assert (await _add(client, hr, "Late", date(2026, 5, 20))).status_code == 201


async def test_an_approved_payroll_month_is_final_for_its_company_only(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    legal_entity: LegalEntity,
) -> None:
    other = LegalEntity(tenant_id=tenant.id, name="Acme Two", code="ACME2")
    session.add(other)
    await session.commit()
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    employee = await _person(session, tenant, "Bina", entity=legal_entity)

    def run(entity: LegalEntity, run_status: PayrollRunStatus, month: int) -> PayrollRun:
        return PayrollRun(
            tenant_id=tenant.id,
            legal_entity_id=entity.id,
            period_year=2026,
            period_month=month,
            effective_date=date(2026, month, 1),
            run_type=PayrollRunType.REGULAR,
            status=run_status,
        )

    session.add_all(
        [
            run(legal_entity, PayrollRunStatus.APPROVED, 4),
            # Computed but not approved: not locked.
            run(legal_entity, PayrollRunStatus.PENDING_REVIEW, 3),
        ]
    )
    await session.commit()

    for_everyone = await _add(client, hr, "Late", date(2026, 4, 14))
    assert for_everyone.status_code == 409, for_everyone.text
    assert (
        "Payroll for April 2026 is approved for Acme Technologies Pvt Ltd"
        in (for_everyone.json()["detail"])
    )
    mine = await _add(client, hr, "Late", date(2026, 4, 14), legal_entity_id=str(legal_entity.id))
    assert mine.status_code == 409, mine.text
    # Acme Two's April is still open.
    theirs = await _add(client, hr, "Late", date(2026, 4, 14), legal_entity_id=str(other.id))
    assert theirs.status_code == 201, theirs.text
    # March is computed, not approved.
    assert (await _add(client, hr, "March", date(2026, 3, 10))).status_code == 201

    spans = (await client.get(f"{API}/leave/holiday-locks", headers=bearer(hr))).json()
    assert spans == [
        {
            "start": "2026-04-01",
            "end": "2026-04-30",
            "legal_entity_id": str(legal_entity.id),
            "reason": "Payroll approved for Acme Technologies Pvt Ltd",
        }
    ]
    # HR's only.
    denied = await client.get(f"{API}/leave/holiday-locks", headers=bearer(employee))
    assert denied.status_code == 403
