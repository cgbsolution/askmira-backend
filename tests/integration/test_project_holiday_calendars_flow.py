"""Project-wise holiday calendars.

A staffing company deploys its people to clients' projects, and the people on
a client's project keep the client's holidays. Each project switches the
company's national holidays, its state holidays and its own list on or off
from a date, so state and project decide together what somebody gets and a
month already worked out keeps the holidays it was paid for. HR starts a
project's list with a copy of the company's and copies lists between projects.
Attendance, leave counting, the calendars and Miraa all read the one resolver.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import AttendanceDay, AttendancePeriodLock, AttendanceStatus
from app.models.audit import AuditLog
from app.models.employee import Employee, EmploymentStatus
from app.models.leave import Holiday, OptionalHolidaySelection, ProjectHolidayRule
from app.models.org import LegalEntity, Location
from app.models.tenant import Tenant
from app.models.timesheets import Project
from app.models.user import User, UserRole
from app.services.attendance import service as attendance_service
from app.services.grounding import service as grounding
from app.services.leave import service as leave_service
from app.services.leave.holidays import holidays_for_employees
from tests.integration.conftest import requires_db
from tests.integration.platform_support import bearer, client  # noqa: F401
from tests.integration.test_attendance_w9_flow import _general_shift

pytestmark = requires_db

API = "/api/v1"
#: "Today" for the calendar rules: past holidays are not edited or copied, and
#: an own calendar starts today or later.
TODAY = date(2026, 6, 15)
YEAR = TODAY.year


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leave_service, "local_today", lambda: TODAY)


async def _project(
    session: AsyncSession, tenant: Tenant, code: str, *, entity: LegalEntity | None = None
) -> Project:
    row = Project(
        tenant_id=tenant.id,
        code=code,
        name=code.replace("-", " "),
        legal_entity_id=entity.id if entity else None,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


def _own_only(tenant: Tenant, project: Project, start: date) -> ProjectHolidayRule:
    """The project keeps only its own holidays from a date."""
    return ProjectHolidayRule(
        tenant_id=tenant.id,
        project_id=project.id,
        effective_from=start,
        national_on=False,
        state_on=False,
        own_on=True,
    )


async def _person(
    session: AsyncSession,
    tenant: Tenant,
    name: str,
    *,
    role: UserRole = UserRole.EMPLOYEE,
    project: Project | None = None,
    entity: LegalEntity | None = None,
    location: Location | None = None,
) -> User:
    slug = uuid.uuid4().hex[:8]
    employee = Employee(
        tenant_id=tenant.id,
        employee_code=f"E{slug}",
        first_name=name,
        work_email=f"{slug}@acme.test",
        status=EmploymentStatus.ACTIVE,
        date_of_joining=date(2024, 1, 1),
        project_id=project.id if project else None,
        legal_entity_id=entity.id if entity else None,
        location_id=location.id if location else None,
    )
    session.add(employee)
    await session.flush()
    user = User(
        tenant_id=tenant.id,
        email=f"{name.lower()}.{slug}@acme.test",
        password_hash="not-a-real-hash",
        full_name=name,
        role=role,
        is_active=True,
        employee_id=employee.id,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


async def _holiday(
    client: httpx.AsyncClient,  # noqa: F811
    hr: User,
    name: str,
    on: date,
    **extra,
) -> dict:
    response = await client.post(
        f"{API}/leave/holidays",
        json={"name": name, "holiday_date": on.isoformat(), **extra},
        headers=bearer(hr),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _days(session: AsyncSession, hr: User, people: list[User], start: date, end: date):
    found = await holidays_for_employees(
        session, hr, [person.employee_id for person in people], start, end
    )
    return [set(found[person.employee_id]) for person in people]


async def _names(client: httpx.AsyncClient, user: User, query: str = "") -> list[str]:  # noqa: F811
    response = await client.get(f"{API}/leave/holidays?year={YEAR}{query}", headers=bearer(user))
    assert response.status_code == 200, response.text
    return [row["name"] for row in response.json()]


async def test_a_project_holiday_is_for_the_people_on_that_project_only(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    legal_entity: LegalEntity,
) -> None:
    dxc = await _project(session, tenant, "DXC-INET", entity=legal_entity)
    internal = await _project(session, tenant, "INTERNAL", entity=legal_entity)
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    on_dxc = await _person(session, tenant, "Deepa", project=dxc)
    on_internal = await _person(session, tenant, "Ishan", project=internal)
    benched = await _person(session, tenant, "Bina")

    republic = TODAY + timedelta(days=5)
    client_day = TODAY + timedelta(days=9)
    await _holiday(client, hr, "Company day", republic)
    made = await _holiday(client, hr, "DXC foundation day", client_day, project_id=str(dxc.id))
    assert made["project_id"] == str(dxc.id)
    assert made["project_name"] == "DXC INET"

    # The resolver every module reads: attendance, leave counting, Home, the feed.
    assert await _days(
        session, hr, [on_dxc, on_internal, benched], TODAY, TODAY + timedelta(days=30)
    ) == [{republic, client_day}, {republic}, {republic}]

    # Each person's own calendar.
    assert await _names(client, on_dxc) == ["Company day", "DXC foundation day"]
    assert await _names(client, on_internal) == ["Company day"]
    # "Everything" for an employee is still not another project's calendar.
    assert await _names(client, on_internal, "&scope=all") == ["Company day"]
    other = await client.get(
        f"{API}/leave/holidays?year={YEAR}&project_id={dxc.id}", headers=bearer(on_internal)
    )
    assert other.status_code == 403
    assert await _names(client, on_dxc, f"&project_id={dxc.id}") == [
        "Company day",
        "DXC foundation day",
    ]

    # HR: a project's calendar, the company's alone, or everything.
    assert await _names(client, hr, f"&project_id={dxc.id}") == [
        "Company day",
        "DXC foundation day",
    ]
    assert await _names(client, hr, f"&project_id={internal.id}") == ["Company day"]
    assert await _names(client, hr, "&scope=company") == ["Company day"]
    assert await _names(client, hr, "&scope=all") == ["Company day", "DXC foundation day"]

    calendars = (
        await client.get(f"{API}/leave/holiday-calendars?year={YEAR}", headers=bearer(hr))
    ).json()
    summary = {c["name"]: (c["holiday_count"], c["own_count"], c["headcount"]) for c in calendars}
    assert summary == {
        "Company calendar": (1, 0, None),
        "DXC INET": (2, 1, 1),
        "INTERNAL": (1, 0, 1),
    }
    assert (
        await client.get(f"{API}/leave/holiday-calendars?year={YEAR}", headers=bearer(on_dxc))
    ).status_code == 403


async def _switch(
    client: httpx.AsyncClient,  # noqa: F811
    user: User,
    project: Project,
    start: date,
    *,
    copy: bool = False,
    only: bool = False,
    **layers: bool,
) -> httpx.Response:
    """Set the switches named and the rest on, or (`only`) just the ones named."""
    if not only:
        layers = {"national": True, "state": True, "own": True, **layers}
    return await client.put(
        f"{API}/leave/holiday-calendars/{project.id}?year={YEAR}",
        json={**layers, "effective_from": start.isoformat(), "copy_company_holidays": copy},
        headers=bearer(user),
    )


async def test_a_project_can_drop_the_companys_holidays_and_start_from_a_copy(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    legal_entity: LegalEntity,
) -> None:
    dxc = await _project(session, tenant, "DXC-INET", entity=legal_entity)
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    on_dxc = await _person(session, tenant, "Deepa", project=dxc)
    on_company = await _person(session, tenant, "Ishan")

    gone_by = TODAY - timedelta(days=5)
    first = TODAY + timedelta(days=5)
    second = TODAY + timedelta(days=10)
    session.add(
        Holiday(tenant_id=tenant.id, name="Already passed", holiday_date=gone_by, year=YEAR)
    )
    await session.commit()
    await _holiday(client, hr, "First", first)
    await _holiday(client, hr, "Second", second)
    span = (gone_by, TODAY + timedelta(days=40))
    own_only = {"national": False, "state": False}

    # Not from a day already worked out.
    backdated = await _switch(client, hr, dxc, TODAY - timedelta(days=1), **own_only)
    assert backdated.status_code == 422, backdated.text
    # Copied holidays need somewhere to apply.
    nowhere = await _switch(client, hr, dxc, TODAY, **own_only, own=False, copy=True)
    assert nowhere.status_code == 422, nowhere.text

    turned_off = await _switch(client, hr, dxc, TODAY, **own_only)
    assert turned_off.status_code == 200, turned_off.text
    body = turned_off.json()
    assert (body["national"], body["state"], body["own"]) == (False, False, True)
    assert body["since"] == TODAY.isoformat() and body["copied"] is None
    # Before the date the company's holidays still count; from it, only the project's.
    assert await _days(session, hr, [on_dxc, on_company], *span) == [
        {gone_by},
        {gone_by, first, second},
    ]

    # Back on, then off again, starting the project's list with a copy.
    assert (await _switch(client, hr, dxc, TODAY)).json()["since"] is None
    seeded = await _switch(client, hr, dxc, TODAY, **own_only, copy=True)
    assert seeded.status_code == 200, seeded.text
    assert seeded.json()["copied"] == {
        "copied": 2,
        "already_there": 0,
        "past": 0,
        "other_company": 0,
    }
    assert seeded.json()["own_count"] == 2
    assert await _days(session, hr, [on_dxc], *span) == [{gone_by, first, second}]
    # Twice is harmless.
    again = await _switch(client, hr, dxc, TODAY, **own_only, copy=True)
    assert again.json()["copied"]["copied"] == 0 and again.json()["own_count"] == 2

    # The client does not give the second one: removed from its calendar only.
    listed = await client.get(
        f"{API}/leave/holidays?year={YEAR}&project_id={dxc.id}", headers=bearer(hr)
    )
    dxc_second = next(r for r in listed.json() if r["name"] == "Second" and r["project_id"])
    assert (
        await client.delete(f"{API}/leave/holidays/{dxc_second['id']}", headers=bearer(hr))
    ).status_code == 204
    # A company holiday added afterwards is not on the project's calendar either.
    third = TODAY + timedelta(days=20)
    await _holiday(client, hr, "Third", third)
    assert await _days(session, hr, [on_dxc, on_company], *span) == [
        {gone_by, first},
        {gone_by, first, second, third},
    ]

    # A change that has started stays as it was when another is made later.
    back = TODAY + timedelta(days=15)
    planned = await _switch(client, hr, dxc, back)
    assert planned.json()["national"] is False  # still off today
    assert planned.json()["upcoming"] == [
        {"effective_from": back.isoformat(), "national": True, "state": True, "own": True}
    ]
    assert await _days(session, hr, [on_dxc], *span) == [{gone_by, first, third}]
    # Asking for what is already in force takes the planned change back.
    cancelled = await _switch(client, hr, dxc, back, **own_only)
    assert cancelled.json()["upcoming"] == []
    assert await _days(session, hr, [on_dxc], *span) == [{gone_by, first}]

    summaries = (
        await session.scalars(
            select(AuditLog.summary)
            .where(AuditLog.entity_type == "project", AuditLog.entity_id == dxc.id)
            .order_by(AuditLog.created_at)
        )
    ).all()
    assert summaries == [
        f"DXC INET gets project holidays from {TODAY}",
        f"DXC INET gets national, state, project holidays from {TODAY}",
        f"DXC INET gets project holidays from {TODAY}",
        f"DXC INET gets project holidays from {TODAY}",
        f"DXC INET gets national, state, project holidays from {back}",
        f"DXC INET gets project holidays from {back}",
    ]
    # Only HR sets it.
    assert (await _switch(client, on_dxc, dxc, TODAY)).status_code == 403


async def test_state_and_project_decide_together_which_holidays_somebody_gets(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    legal_entity: LegalEntity,
    location: Location,
) -> None:
    """A workspace like Artbox: one project's people sit in several states."""
    mumbai = Location(
        tenant_id=tenant.id,
        legal_entity_id=legal_entity.id,
        name="Mumbai",
        code="BOM",
        city="Mumbai",
        state_code="MH",
    )
    session.add(mumbai)
    await session.commit()
    artbox = await _project(session, tenant, "ARTBOX")
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    karnataka = await _person(session, tenant, "Kavya", project=artbox, location=location)
    maharashtra = await _person(session, tenant, "Mihir", project=artbox, location=mumbai)
    nowhere = await _person(session, tenant, "Nina", project=artbox)
    off_project = await _person(session, tenant, "Omkar", location=mumbai)
    everyone = [karnataka, maharashtra, nowhere, off_project]

    days = {
        name: TODAY + timedelta(days=n)
        for n, name in enumerate(("national", "ka", "mh", "office", "own", "own_ka"), start=20)
    }
    await _holiday(client, hr, "National", days["national"])
    await _holiday(client, hr, "Karnataka", days["ka"], state_code="KA")
    await _holiday(client, hr, "Maharashtra", days["mh"], state_code="MH")
    await _holiday(client, hr, "Mumbai office", days["office"], location_id=str(mumbai.id))
    await _holiday(client, hr, "Client day", days["own"], project_id=str(artbox.id))
    # One project's holiday in one state.
    await _holiday(
        client, hr, "Client KA day", days["own_ka"], project_id=str(artbox.id), state_code="KA"
    )
    span = (TODAY, TODAY + timedelta(days=40))

    async def got() -> list[set[str]]:
        by_date = {day: name for name, day in days.items()}
        return [{by_date[d] for d in found} for found in await _days(session, hr, everyone, *span)]

    off_project_days = {"national", "mh", "office"}
    assert await got() == [
        {"national", "ka", "own", "own_ka"},
        {"national", "mh", "office", "own"},
        {"national", "own"},
        off_project_days,
    ]

    # Each switch on its own, then every one off: no holidays for the project
    # and no change for anybody else.
    switches = {
        "national": ({"ka", "own", "own_ka"}, {"mh", "office", "own"}, {"own"}),
        "state": ({"national", "own", "own_ka"}, {"national", "own"}, {"national", "own"}),
        "own": ({"national", "ka"}, {"national", "mh", "office"}, {"national"}),
    }
    for layer, expected in switches.items():
        saved = await _switch(client, hr, artbox, TODAY, **{layer: False})
        assert saved.status_code == 200, saved.text
        assert await got() == [*expected, off_project_days], layer
    nothing = await _switch(client, hr, artbox, TODAY, national=False, state=False, own=False)
    assert nothing.json()["holiday_count"] == 0
    assert await got() == [set(), set(), set(), off_project_days]
    assert await _names(client, karnataka) == []
    await _switch(client, hr, artbox, TODAY)

    # HR sees what the project's people in one state get, and one state's
    # company list without any project's.
    in_state = f"&project_id={artbox.id}&state_code="
    assert await _names(client, hr, f"{in_state}KA") == [
        "National",
        "Karnataka",
        "Client day",
        "Client KA day",
    ]
    assert await _names(client, hr, f"{in_state}MH") == [
        "National",
        "Maharashtra",
        "Mumbai office",
        "Client day",
    ]
    assert await _names(client, hr, "&state_code=KA") == ["National", "Karnataka"]
    assert await _names(client, hr, "&state_code=KA&scope=all") == [
        "National",
        "Karnataka",
        "Client day",
        "Client KA day",
    ]

    # Who has no work location, and so no state holidays, is counted.
    calendars = (
        await client.get(f"{API}/leave/holiday-calendars?year={YEAR}", headers=bearer(hr))
    ).json()
    assert {c["name"]: c["without_location"] for c in calendars} == {
        "Company calendar": 2,  # Hari and Nina
        "ARTBOX": 1,
    }


async def test_one_switch_never_undoes_another(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
) -> None:
    """Two quick changes, two people, or one planned ahead: each change keeps
    the switches it does not name as they are on its date."""
    dxc = await _project(session, tenant, "DXC-INET")
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)

    def now(body: dict) -> tuple[bool, bool, bool]:
        return body["national"], body["state"], body["own"]

    await _switch(client, hr, dxc, TODAY, only=True, national=False)
    both = await _switch(client, hr, dxc, TODAY, only=True, own=False)
    assert now(both.json()) == (False, True, False)

    # Planned: national back on in ten days. State off in twenty keeps it on.
    soon, later = TODAY + timedelta(days=10), TODAY + timedelta(days=20)
    await _switch(client, hr, dxc, soon, only=True, national=True)
    planned = await _switch(client, hr, dxc, later, only=True, state=False)
    assert now(planned.json()) == (False, True, False)
    assert planned.json()["upcoming"] == [
        {"effective_from": soon.isoformat(), "national": True, "state": True, "own": False},
        {"effective_from": later.isoformat(), "national": True, "state": False, "own": False},
    ]
    # On a planned day itself, its own switches are the ones kept.
    same_day = await _switch(client, hr, dxc, soon, only=True, own=True)
    assert same_day.json()["upcoming"] == [
        {"effective_from": soon.isoformat(), "national": True, "state": True, "own": True}
    ]
    # Copying needs the project's own holidays on, on that date.
    refused = await _switch(client, hr, dxc, TODAY, only=True, state=False, copy=True)
    assert refused.status_code == 422, refused.text


async def test_switching_holidays_off_frees_optional_choices_and_respects_locks(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
) -> None:
    dxc = await _project(session, tenant, "DXC-INET")
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    on_dxc = await _person(session, tenant, "Deepa", project=dxc)
    on_company = await _person(session, tenant, "Ishan")
    floating = await _holiday(client, hr, "Floating", TODAY + timedelta(days=30), is_optional=True)
    for person in (on_dxc, on_company):
        session.add(
            OptionalHolidaySelection(
                tenant_id=tenant.id,
                employee_id=person.employee_id,
                holiday_id=uuid.UUID(floating["id"]),
                year=YEAR,
            )
        )
    # Payroll has been locked to the end of the month, ahead of time.
    locked_to = date(2026, 6, 30)
    session.add(
        AttendancePeriodLock(
            tenant_id=tenant.id,
            period_start=date(2026, 6, 1),
            period_end=locked_to,
            locked_by_user_id=hr.id,
            locked_at=datetime.now(UTC),
        )
    )
    await session.commit()

    refused = await _switch(client, hr, dxc, TODAY, national=False)
    assert refused.status_code == 409 and "01 Jul 2026" in refused.json()["detail"]
    assert (await session.scalar(select(func.count(ProjectHolidayRule.id)))) == 0

    open_day = locked_to + timedelta(days=1)
    saved = await _switch(client, hr, dxc, open_day, national=False)
    assert saved.status_code == 200, saved.text
    # Deepa's choice no longer counts against her quota; Ishan's stands.
    left = (await session.scalars(select(OptionalHolidaySelection.employee_id))).all()
    assert left == [on_company.employee_id]


async def test_copying_a_calendar_skips_what_is_there_past_days_and_other_companies(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    legal_entity: LegalEntity,
) -> None:
    other_entity = LegalEntity(tenant_id=tenant.id, name="Acme Two", code="ACME2")
    session.add(other_entity)
    await session.commit()
    dxc = await _project(session, tenant, "DXC-INET", entity=legal_entity)
    jio = await _project(session, tenant, "JIO", entity=legal_entity)
    session.add(_own_only(tenant, dxc, TODAY))
    await session.commit()
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    employee = await _person(session, tenant, "Deepa", project=dxc)

    one, two, three, four = (TODAY + timedelta(days=n) for n in (3, 6, 9, 12))
    session.add(
        Holiday(
            tenant_id=tenant.id, name="Passed", holiday_date=TODAY - timedelta(days=2), year=YEAR
        )
    )
    await session.commit()
    await _holiday(client, hr, "National", one)
    await _holiday(client, hr, "Other company's", two, legal_entity_id=str(other_entity.id))
    await _holiday(client, hr, "Karnataka", three, state_code="KA")
    await _holiday(client, hr, "Client's own name", one, project_id=str(dxc.id))

    copy = {"year": YEAR, "to_project_id": str(dxc.id)}
    first = await client.post(f"{API}/leave/holidays/copy", json=copy, headers=bearer(hr))
    assert first.status_code == 200, first.text
    assert first.json() == {"copied": 1, "already_there": 1, "past": 1, "other_company": 1}
    copied = (
        await session.scalars(
            select(Holiday).where(Holiday.project_id == dxc.id, Holiday.name == "Karnataka")
        )
    ).one()
    assert copied.state_code == "KA"
    # Twice is harmless.
    again = await client.post(f"{API}/leave/holidays/copy", json=copy, headers=bearer(hr))
    assert again.json()["copied"] == 0

    # Project to project: what DXC's people get, less what JIO's already have.
    await _holiday(client, hr, "DXC only", four, project_id=str(dxc.id))
    across = await client.post(
        f"{API}/leave/holidays/copy",
        json={"year": YEAR, "to_project_id": str(jio.id), "from_project_id": str(dxc.id)},
        headers=bearer(hr),
    )
    assert across.status_code == 200, across.text
    # JIO follows the company calendar: one and three are already its people's.
    assert across.json() == {"copied": 1, "already_there": 2, "past": 1, "other_company": 0}
    assert await _names(client, hr, f"&project_id={jio.id}") == [
        "Passed",
        "National",
        "Other company's",
        "Karnataka",
        "DXC only",
    ]

    same = await client.post(
        f"{API}/leave/holidays/copy",
        json={"year": YEAR, "to_project_id": str(dxc.id), "from_project_id": str(dxc.id)},
        headers=bearer(hr),
    )
    assert same.status_code == 422
    assert (
        await client.post(f"{API}/leave/holidays/copy", json=copy, headers=bearer(employee))
    ).status_code == 403
    audit_rows = (
        await session.scalars(
            select(AuditLog.summary).where(
                AuditLog.entity_type == "holiday", AuditLog.summary.like("Copied holiday%")
            )
        )
    ).all()
    assert sorted(audit_rows) == sorted(
        [
            f"Copied holiday Karnataka on {three} to DXC INET",
            f"Copied holiday DXC only on {four} to JIO",
        ]
    )


async def test_adding_and_editing_a_project_holiday_is_checked(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
    other_tenant: Tenant,
    legal_entity: LegalEntity,
) -> None:
    other_entity = LegalEntity(tenant_id=tenant.id, name="Acme Two", code="ACME2")
    session.add(other_entity)
    await session.commit()
    dxc = await _project(session, tenant, "DXC-INET", entity=legal_entity)
    foreign = await _project(session, other_tenant, "GLOBEX")
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    on_dxc = await _person(session, tenant, "Deepa", project=dxc)
    on_company = await _person(session, tenant, "Ishan")
    day = TODAY + timedelta(days=7)
    body = {"name": "Client day", "holiday_date": day.isoformat()}

    async def post(**extra):
        return await client.post(
            f"{API}/leave/holidays", json={**body, **extra}, headers=bearer(hr)
        )

    # Another workspace's project cannot be named.
    assert (await post(project_id=str(foreign.id))).status_code == 404
    # Nor a company the project does not belong to.
    mismatch = await post(project_id=str(dxc.id), legal_entity_id=str(other_entity.id))
    assert mismatch.status_code == 422, mismatch.text
    assert (await post(project_id=str(dxc.id))).status_code == 201
    duplicate = await post(project_id=str(dxc.id))
    assert duplicate.status_code == 409
    assert "project's calendar" in duplicate.json()["detail"]
    # The same date on the company calendar is a different calendar.
    assert (await post()).status_code == 201

    # An optional company holiday both chose; moved to DXC's calendar, the
    # other person's choice goes so it stops counting against their quota.
    optional = await _holiday(client, hr, "Floating", day + timedelta(days=3), is_optional=True)
    for person in (on_dxc, on_company):
        session.add(
            OptionalHolidaySelection(
                tenant_id=tenant.id,
                employee_id=person.employee_id,
                holiday_id=uuid.UUID(optional["id"]),
                year=YEAR,
            )
        )
    await session.commit()
    moved = await client.patch(
        f"{API}/leave/holidays/{optional['id']}",
        json={"project_id": str(dxc.id)},
        headers=bearer(hr),
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["project_name"] == "DXC INET"
    kept = (
        await session.scalars(
            select(OptionalHolidaySelection.employee_id).where(
                OptionalHolidaySelection.holiday_id == uuid.UUID(optional["id"])
            )
        )
    ).all()
    assert kept == [on_dxc.employee_id]
    edit_audit = (
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.entity_id == uuid.UUID(optional["id"]))
            .order_by(AuditLog.created_at.desc())
        )
    ).first()
    assert edit_audit.changes["opt_ins_dropped"] == 1
    assert edit_audit.changes["before"]["project_id"] is None

    # Back to the company calendar.
    back = await client.patch(
        f"{API}/leave/holidays/{optional['id']}", json={"project_id": None}, headers=bearer(hr)
    )
    assert back.status_code == 200, back.text
    assert back.json()["project_id"] is None


async def test_a_project_with_its_own_holidays_can_still_be_deleted(
    session: AsyncSession,
    client: httpx.AsyncClient,  # noqa: F811
    tenant: Tenant,
) -> None:
    dxc = await _project(session, tenant, "DXC-INET")
    hr = await _person(session, tenant, "Hari", role=UserRole.ADMIN)
    await _holiday(client, hr, "Client one", TODAY + timedelta(days=3), project_id=str(dxc.id))
    await _holiday(client, hr, "Client two", TODAY + timedelta(days=4), project_id=str(dxc.id))
    await _holiday(client, hr, "Company", TODAY + timedelta(days=4))

    gone = await client.delete(f"{API}/timesheets/projects/{dxc.id}", headers=bearer(hr))
    assert gone.status_code == 204, gone.text
    left = (await session.scalars(select(Holiday.name).where(Holiday.tenant_id == tenant.id))).all()
    assert left == ["Company"]
    record = (
        await session.scalars(
            select(AuditLog).where(AuditLog.entity_type == "project", AuditLog.entity_id == dxc.id)
        )
    ).one()
    assert record.changes["holidays_removed"] == 2


async def test_attendance_follows_the_project_calendar(
    session: AsyncSession,
    tenant: Tenant,
    hr_user: User,
    legal_entity: LegalEntity,
    location: Location,
) -> None:
    """Worked out by attendance itself: a project's holiday is a holiday for its
    people only, and the company's stop counting from its own-calendar date."""
    monday = date(2026, 4, 6)
    tuesday = monday + timedelta(days=1)
    await _general_shift(session, hr_user)
    dxc = await _project(session, tenant, "DXC-INET", entity=legal_entity)
    session.add(_own_only(tenant, dxc, tuesday))
    on_dxc = await _person(
        session, tenant, "Deepa", project=dxc, entity=legal_entity, location=location
    )
    on_company = await _person(session, tenant, "Ishan", entity=legal_entity, location=location)
    session.add_all(
        [
            Holiday(
                tenant_id=tenant.id,
                name="Client day",
                holiday_date=monday,
                year=2026,
                project_id=dxc.id,
            ),
            Holiday(tenant_id=tenant.id, name="Company day", holiday_date=tuesday, year=2026),
        ]
    )
    await session.commit()
    await attendance_service.recompute_range(
        session,
        hr_user,
        employee_ids=[on_dxc.employee_id, on_company.employee_id],
        start=monday,
        end=tuesday,
    )
    days = {
        (d.employee_id, d.attendance_date): d.status
        for d in (await session.scalars(select(AttendanceDay))).all()
    }
    assert days[(on_dxc.employee_id, monday)] is AttendanceStatus.HOLIDAY
    assert days[(on_dxc.employee_id, tuesday)] is AttendanceStatus.ABSENT
    assert days[(on_company.employee_id, monday)] is AttendanceStatus.ABSENT
    assert days[(on_company.employee_id, tuesday)] is AttendanceStatus.HOLIDAY


async def test_miraa_reads_only_the_askers_own_project_holidays(
    session: AsyncSession,
    tenant: Tenant,
) -> None:
    """Grounding reads holiday rows directly: a client's holidays must not reach
    somebody on another project, nor the company's once a project keeps its own."""
    soon = date.today() + timedelta(days=5)
    dxc = await _project(session, tenant, "DXC-INET")
    jio = await _project(session, tenant, "JIO")
    session.add(_own_only(tenant, jio, date.today()))
    on_dxc = await _person(session, tenant, "Deepa", project=dxc)
    on_jio = await _person(session, tenant, "Jaya", project=jio)
    benched = await _person(session, tenant, "Bina")
    rows = {
        "company": Holiday(tenant_id=tenant.id, name="Company", holiday_date=soon, year=soon.year),
        "dxc": Holiday(
            tenant_id=tenant.id, name="DXC", holiday_date=soon, year=soon.year, project_id=dxc.id
        ),
        "jio": Holiday(
            tenant_id=tenant.id, name="JIO", holiday_date=soon, year=soon.year, project_id=jio.id
        ),
    }
    session.add_all(rows.values())
    await session.commit()

    async def reached(user: User) -> set[str]:
        result = await grounding.retrieve(session, user, sources=("holidays",))
        names = {str(row.id): key for key, row in rows.items()}
        return {names[r.record_id] for r in result.records}

    assert await reached(on_dxc) == {"company", "dxc"}
    assert await reached(on_jio) == {"jio"}
    assert await reached(benched) == {"company"}
