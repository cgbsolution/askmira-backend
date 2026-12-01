"""A shift for everyone on a project, from a date.

One client works six days, another alternate Saturdays. HR gives the project a
shift; its people work it unless they have a shift or roster of their own. The
most specific wins: person, project, company, workspace default. Steps are
dated and one that has started is never edited, so days already worked out
keep the shift they had, and no step reaches into a locked period.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import (
    AttendanceDay,
    AttendancePeriodLock,
    AttendanceStatus,
    ProjectShift,
    Shift,
    ShiftAssignment,
)
from app.models.audit import AuditLog
from app.models.employee import Employee, EmploymentStatus
from app.models.org import LegalEntity, Location
from app.models.tenant import Tenant
from app.models.timesheets import Project
from app.models.user import User, UserRole
from app.services.attendance import service as attendance_service
from app.services.leave import service as leave_service
from app.services.payroll import salary_days
from tests.integration.conftest import requires_db
from tests.integration.platform_support import bearer, client, make_person  # noqa: F401

pytestmark = requires_db

API = "/api/v1"
APRIL = (date(2026, 4, 1), date(2026, 4, 30))
# April 2026's Saturdays: 4 (1st), 11 (2nd), 18 (3rd), 25 (4th).
SATURDAYS = [date(2026, 4, n) for n in (4, 11, 18, 25)]


async def _shift(client: httpx.AsyncClient, hr: User, code: str, **extra) -> dict:  # noqa: F811
    made = await client.post(
        f"{API}/attendance/shifts",
        json={
            "code": code,
            "name": f"{code} shift",
            "start_time": "09:30",
            "end_time": "18:30",
            "half_day_threshold_minutes": 240,
            "full_day_threshold_minutes": 420,
            "weekly_off_days": [6, 7],
            **extra,
        },
        headers=bearer(hr),
    )
    assert made.status_code == 201, made.text
    return made.json()


async def _set(
    client: httpx.AsyncClient,  # noqa: F811
    user: User,
    project: Project,
    shift: dict | None,
    start: date,
) -> httpx.Response:
    return await client.put(
        f"{API}/attendance/project-shifts/{project.id}",
        json={"shift_id": shift["id"] if shift else None, "effective_from": start.isoformat()},
        headers=bearer(user),
    )


async def _project(session: AsyncSession, tenant: Tenant, code: str) -> Project:
    row = Project(tenant_id=tenant.id, code=code, name=code.replace("-", " "))
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def _employee(
    session: AsyncSession,
    tenant: Tenant,
    code: str,
    *,
    project: Project | None = None,
    entity: LegalEntity | None = None,
) -> Employee:
    row = Employee(
        tenant_id=tenant.id,
        employee_code=code,
        first_name=code.title(),
        work_email=f"{code.lower()}-{uuid.uuid4().hex[:6]}@acme.test",
        status=EmploymentStatus.ACTIVE,
        date_of_joining=date(2024, 1, 1),
        project_id=project.id if project else None,
        legal_entity_id=entity.id if entity else None,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def test_the_most_specific_shift_wins_and_only_from_its_date(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    legal_entity: LegalEntity,
) -> None:
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Hari HR")
    await _shift(client, hr, "GEN")  # workspace default: Saturday and Sunday off
    six = await _shift(client, hr, "SIX", weekly_off_days=[7])  # the company's
    alternate = await _shift(
        client, hr, "ALT", weekly_off_days=[7], alternate_off_weeks={"6": [2, 4]}
    )
    five = await _shift(client, hr, "FIVE")
    legal_entity.default_shift_id = uuid.UUID(six["id"])
    await session.commit()
    dxc = await _project(session, tenant, "DXC-INET")

    on_project = await _employee(session, tenant, "P1", project=dxc, entity=legal_entity)
    own_shift = await _employee(session, tenant, "P2", project=dxc, entity=legal_entity)
    on_company = await _employee(session, tenant, "C1", entity=legal_entity)
    on_nothing = await _employee(session, tenant, "W1")
    session.add(
        ShiftAssignment(
            tenant_id=tenant.id,
            employee_id=own_shift.id,
            shift_id=uuid.UUID(five["id"]),
            effective_from=date(2024, 1, 1),
        )
    )
    await session.commit()

    # DXC works alternate Saturdays from the 10th, then the company's week again.
    for shift, start in ((alternate, date(2026, 4, 10)), (None, date(2026, 4, 20))):
        saved = await _set(client, hr, dxc, shift, start)
        assert saved.status_code == 200, saved.text
    assert [s["effective_from"] for s in saved.json()["steps"]] == ["2026-04-20", "2026-04-10"]

    people = [on_project, own_shift, on_company, on_nothing]
    resolver = await attendance_service.ShiftResolver.load(
        session, hr, [p.id for p in people], *APRIL
    )

    def saturdays_off(person: Employee) -> list[int]:
        return [d.day for d in SATURDAYS if resolver.resolve(person.id, d).is_off(d)]

    # 4th: not started, the company's six days. 11th: ALT's 2nd Saturday.
    # 18th: ALT's 3rd Saturday is worked. 25th: back to six days.
    assert saturdays_off(on_project) == [11]
    assert saturdays_off(own_shift) == [4, 11, 18, 25]
    assert saturdays_off(on_company) == []
    assert saturdays_off(on_nothing) == [4, 11, 18, 25]

    # Attendance, leave counting and payroll's working days agree.
    await attendance_service.recompute_range(
        session, hr, employee_ids=[p.id for p in people], start=SATURDAYS[0], end=SATURDAYS[-1]
    )
    rows = (
        await session.scalars(
            select(AttendanceDay).where(
                AttendanceDay.employee_id == on_project.id,
                AttendanceDay.attendance_date.in_(SATURDAYS),
            )
        )
    ).all()
    assert {r.attendance_date.day: r.status for r in rows} == {
        4: AttendanceStatus.ABSENT,
        11: AttendanceStatus.WEEK_OFF,
        18: AttendanceStatus.ABSENT,
        25: AttendanceStatus.ABSENT,
    }
    is_off = await leave_service._weekly_off_check(session, hr, on_project.id, *APRIL)
    assert [d.day for d in SATURDAYS if is_off(d)] == [11]

    def working_days(person: Employee) -> Decimal:
        return salary_days.salary_days(
            "working_days",
            period_start=APRIL[0],
            period_end=APRIL[1],
            window=APRIL,
            lop_days=Decimal(0),
            is_off=lambda day: resolver.resolve(person.id, day).is_off(day),
        ).working_days

    # 30 days less four Sundays, less the one Saturday off.
    assert [working_days(p) for p in people] == [25, 22, 26, 22]


async def test_setting_a_project_shift_is_checked(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    other_tenant: Tenant,
    location: Location,
) -> None:
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Hari HR")
    ops = await make_person(session, tenant, role=UserRole.SUB_ADMIN, name="Olga Ops")
    staff = await make_person(session, tenant, role=UserRole.EMPLOYEE, name="Sunil Staff")
    await _shift(client, hr, "GEN")
    six = await _shift(client, hr, "SIX", weekly_off_days=[7])
    site = await _shift(client, hr, "SITE", location_id=str(location.id))
    other = Shift(
        tenant_id=other_tenant.id,
        code="FOREIGN",
        name="Foreign",
        start_time=time(9),
        end_time=time(18),
    )
    session.add(other)
    await session.commit()
    foreign_shift = {"id": str(other.id)}
    dxc = await _project(session, tenant, "DXC-INET")
    foreign = await _project(session, other_tenant, "GLOBEX")
    today = await attendance_service.local_today(session, hr)

    # Only HR, and only this workspace's projects and shifts.
    assert (await _set(client, staff, dxc, six, today)).status_code == 403
    listing = f"{API}/attendance/project-shifts"
    assert (await client.get(listing, headers=bearer(staff))).status_code == 403
    assert (await _set(client, hr, foreign, six, today)).status_code == 404
    assert (await _set(client, hr, dxc, foreign_shift, today)).status_code == 404
    # A shift for one site is given person by person.
    refused = await _set(client, hr, dxc, site, today)
    assert refused.status_code == 422 and "person by person" in refused.json()["detail"]

    # Nothing set and nothing asked for: nothing is written.
    assert (await _set(client, hr, dxc, None, today)).json()["steps"] == []

    # A scheduled change is replaced by one on or before its date.
    for shift, start in (
        (six, today),
        (None, today + timedelta(days=30)),
        (None, today + timedelta(days=10)),
    ):
        saved = await _set(client, ops, dxc, shift, start)
        assert saved.status_code == 200, saved.text
    assert [(s["effective_from"], s["shift_id"]) for s in saved.json()["steps"]] == [
        ((today + timedelta(days=10)).isoformat(), None),
        (today.isoformat(), six["id"]),
    ]
    # Asking for what is already in force cancels what was scheduled.
    cancelled = await _set(client, hr, dxc, six, today + timedelta(days=10))
    assert [s["shift_id"] for s in cancelled.json()["steps"]] == [six["id"]]
    listed = (await client.get(listing, headers=bearer(hr))).json()
    assert [(p["name"], len(p["steps"])) for p in listed] == [("DXC INET", 1)]

    # Not before a step that has started.
    early = await _set(client, hr, dxc, None, today - timedelta(days=1))
    assert early.status_code == 409 and "already has a change" in early.json()["detail"]

    # A shift the project works cannot be switched off.
    body = {**six, "active": False}
    for key in ("id", "code", "is_default"):
        body.pop(key)
    retiring = await client.put(
        f"{API}/attendance/shifts/{six['id']}", json=body, headers=bearer(hr)
    )
    assert retiring.status_code == 409 and "DXC INET" in retiring.json()["detail"]
    still = (await client.get(f"{API}/attendance/shifts", headers=bearer(hr))).json()
    assert six["id"] in {s["id"] for s in still}

    changes = (
        await session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_type == "project", AuditLog.entity_id == dxc.id
            )
        )
    ) or 0
    assert changes == 4


async def test_a_project_shift_never_reaches_a_locked_day(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
) -> None:
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Hari HR")
    six = await _shift(client, hr, "SIX", weekly_off_days=[7])
    dxc = await _project(session, tenant, "DXC-INET")
    session.add(
        AttendancePeriodLock(
            tenant_id=tenant.id,
            period_start=APRIL[0],
            period_end=APRIL[1],
            locked_by_user_id=hr.id,
            locked_at=datetime.now(UTC),
        )
    )
    await session.commit()

    # Inside the lock, and before it, which would change every locked day.
    for start in (date(2026, 4, 15), date(2026, 3, 1), APRIL[1]):
        refused = await _set(client, hr, dxc, six, start)
        assert refused.status_code == 409, refused.text
        assert "01 May 2026" in refused.json()["detail"]
    assert (await _set(client, hr, dxc, six, date(2026, 5, 1))).status_code == 200


async def test_a_project_is_deleted_with_its_shifts(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
) -> None:
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Hari HR")
    six = await _shift(client, hr, "SIX", weekly_off_days=[7])
    dxc = await _project(session, tenant, "DXC-INET")
    today = await attendance_service.local_today(session, hr)
    assert (await _set(client, hr, dxc, six, today)).status_code == 200

    gone = await client.delete(f"{API}/timesheets/projects/{dxc.id}", headers=bearer(hr))
    assert gone.status_code == 204, gone.text
    assert (await session.scalar(select(func.count(ProjectShift.id)))) == 0
