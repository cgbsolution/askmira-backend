"""People who do not punch in and out (directors, some admins).

Listed from a date, their working days are present without a punch: never
absent, never a missed punch, never in the absent report email, never loss of
pay. Holidays, week offs and leave still apply. Ending the entry puts them back
on punches from the next day only; a locked month never moves; only an admin
changes the list, and nobody with a manager changes it for themselves.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user
from app.db.session import get_session
from app.main import app
from app.models.attendance import AttendanceDay, AttendancePeriodLock, AttendanceStatus
from app.models.audit import AuditAction, AuditLog
from app.models.employee import Employee
from app.models.user import User, UserRole
from app.schemas.attendance import PunchExemptionCreate, PunchExemptionEnd
from app.services.attendance import reminders, review, setup
from app.services.attendance import service as attendance_service
from tests.integration.conftest import requires_db
from tests.integration.test_attendance_w7_flow import _general_shift, _person

pytestmark = requires_db


async def _window(session: AsyncSession, user: User) -> tuple[date, date, date]:
    """(1st of last month, yesterday, today) where the workspace is."""
    today = await attendance_service.local_today(session, user)
    last_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    return last_month, today - timedelta(days=1), today


async def _days(session: AsyncSession, employee: Employee, first: date, last: date):
    rows = (
        await session.scalars(
            select(AttendanceDay)
            .where(
                AttendanceDay.employee_id == employee.id,
                AttendanceDay.attendance_date.between(first, last),
            )
            .order_by(AttendanceDay.attendance_date)
            .execution_options(populate_existing=True)
        )
    ).all()
    return {row.attendance_date: row for row in rows}


def _weekday(day: date) -> bool:
    return day.isoweekday() < 6


@pytest.fixture
async def director(session, tenant, legal_entity, location, hr_user):
    await _general_shift(session, hr_user)
    person, login = await _person(
        session, tenant, legal_entity, location, code="DIR1", role=UserRole.ADMIN
    )
    first, yesterday, _ = await _window(session, hr_user)
    # Never punches: every working day so far is absent.
    await attendance_service.recompute_range(
        session, hr_user, employee_ids=[person.id], start=first, end=yesterday
    )
    return person, login


async def test_someone_who_does_not_punch_is_present_and_never_gets_the_absent_report(
    session, hr_user, director
):
    person, _login = director
    first, yesterday, today = await _window(session, hr_user)
    before = await _days(session, person, first, yesterday)
    working = [d for d in before if _weekday(d)]
    assert working and all(before[d].status is AttendanceStatus.ABSENT for d in working)
    assert person.id in await reminders.open_absent_days(
        session, hr_user, start=first, end=yesterday
    )

    listed = await setup.list_punch_exemptions(session, hr_user)
    assert listed.rows == []
    # Early enough to clear the whole absent-report window.
    assert listed.suggested_from == first

    added = await setup.add_punch_exemption(
        session,
        hr_user,
        PunchExemptionCreate(
            employee_id=person.id, effective_from=listed.suggested_from, reason="  Director  "
        ),
    )
    assert added.employee_code == "DIR1"
    assert added.effective_to is None
    assert added.reason == "Director"

    after = await _days(session, person, first, yesterday)
    for day in working:
        assert after[day].status is AttendanceStatus.PRESENT, day
        assert float(after[day].payable_fraction) == 1
        assert after[day].computation_note == "Punch not required"
    for day in (d for d in after if not _weekday(d)):
        assert after[day].status is AttendanceStatus.WEEK_OFF

    # Nothing left to email them about.
    open_days = await reminders.open_absent_days(session, hr_user, start=first, end=yesterday)
    assert person.id not in open_days
    sent = await reminders.send_absent_reports(session, hr_user, today=today, now=datetime.now(UTC))
    assert sent["people_reminded"] == 0

    # Team today says so instead of "not in yet".
    board = await review.team_today(session, hr_user)
    [row] = [m for m in board.members if m.employee_id == person.id]
    assert row.state == ("no_punch_needed" if _weekday(today) else "week_off")

    # The list shows them, and the change is audited.
    assert [r.employee_id for r in (await setup.list_punch_exemptions(session, hr_user)).rows] == [
        person.id
    ]
    audited = (
        await session.scalars(
            select(AuditLog).where(
                AuditLog.entity_type == "punch_exemption", AuditLog.action == AuditAction.CREATE
            )
        )
    ).all()
    assert len(audited) == 1
    assert audited[0].changes["days_recomputed"] == len(after)


async def test_ending_puts_them_back_on_punches_from_the_next_day_only(session, hr_user, director):
    person, _login = director
    first, yesterday, _today = await _window(session, hr_user)
    added = await setup.add_punch_exemption(
        session, hr_user, PunchExemptionCreate(employee_id=person.id, effective_from=first)
    )
    last_day = first + timedelta(days=9)

    # A last day before the start, or not earlier than the current end, is refused.
    with pytest.raises(HTTPException) as before_start:
        await setup.end_punch_exemption(
            session, hr_user, added.id, PunchExemptionEnd(effective_to=first - timedelta(days=1))
        )
    assert before_start.value.status_code == 422

    ended = await setup.end_punch_exemption(
        session, hr_user, added.id, PunchExemptionEnd(effective_to=last_day)
    )
    assert ended.effective_to == last_day
    with pytest.raises(HTTPException) as later:
        await setup.end_punch_exemption(
            session, hr_user, added.id, PunchExemptionEnd(effective_to=last_day + timedelta(days=3))
        )
    assert later.value.status_code == 422

    days = await _days(session, person, first, yesterday)
    for day, row in days.items():
        if not _weekday(day):
            continue
        expected = AttendanceStatus.PRESENT if day <= last_day else AttendanceStatus.ABSENT
        assert row.status is expected, day

    # Overlapping the ended span is refused; starting after it is fine.
    with pytest.raises(HTTPException) as overlap:
        await setup.add_punch_exemption(
            session, hr_user, PunchExemptionCreate(employee_id=person.id, effective_from=last_day)
        )
    assert overlap.value.status_code == 409
    again = await setup.add_punch_exemption(
        session,
        hr_user,
        PunchExemptionCreate(employee_id=person.id, effective_from=last_day + timedelta(days=1)),
    )

    # Deleting an entry made by mistake: its days are judged from punches again.
    await setup.delete_punch_exemption(session, hr_user, again.id)
    days = await _days(session, person, first, yesterday)
    assert all(
        row.status is AttendanceStatus.ABSENT
        for day, row in days.items()
        if _weekday(day) and day > last_day
    )
    assert len((await setup.list_punch_exemptions(session, hr_user)).rows) == 1


async def test_locked_days_never_move(session, tenant, hr_user, director):
    person, _login = director
    first, yesterday, today = await _window(session, hr_user)
    this_month = today.replace(day=1)
    session.add(
        AttendancePeriodLock(
            tenant_id=tenant.id,
            period_start=first,
            period_end=this_month - timedelta(days=1),
            locked_at=datetime.now(UTC),
        )
    )
    await session.commit()

    listed = await setup.list_punch_exemptions(session, hr_user)
    assert listed.first_open_day == this_month
    assert listed.suggested_from == this_month

    with pytest.raises(HTTPException) as locked:
        await setup.add_punch_exemption(
            session, hr_user, PunchExemptionCreate(employee_id=person.id, effective_from=first)
        )
    assert locked.value.status_code == 409
    assert "locked" in locked.value.detail

    await setup.add_punch_exemption(
        session, hr_user, PunchExemptionCreate(employee_id=person.id, effective_from=this_month)
    )
    days = await _days(session, person, first, yesterday)
    for day, row in days.items():
        if not _weekday(day):
            continue
        expected = AttendanceStatus.ABSENT if day < this_month else AttendanceStatus.PRESENT
        assert row.status is expected, day


async def test_a_locked_entry_is_ended_not_deleted(session, tenant, hr_user, director):
    person, _login = director
    first, _yesterday, today = await _window(session, hr_user)
    added = await setup.add_punch_exemption(
        session, hr_user, PunchExemptionCreate(employee_id=person.id, effective_from=first)
    )
    this_month = today.replace(day=1)
    session.add(
        AttendancePeriodLock(
            tenant_id=tenant.id,
            period_start=first,
            period_end=this_month - timedelta(days=1),
            locked_at=datetime.now(UTC),
        )
    )
    await session.commit()

    with pytest.raises(HTTPException) as deleted:
        await setup.delete_punch_exemption(session, hr_user, added.id)
    assert deleted.value.status_code == 409
    assert "end it instead" in deleted.value.detail
    # Ending inside the locked month would change paid days.
    with pytest.raises(HTTPException) as early:
        await setup.end_punch_exemption(
            session, hr_user, added.id, PunchExemptionEnd(effective_to=first + timedelta(days=3))
        )
    assert early.value.status_code == 409
    ended = await setup.end_punch_exemption(
        session, hr_user, added.id, PunchExemptionEnd(effective_to=this_month - timedelta(days=1))
    )
    assert ended.effective_to == this_month - timedelta(days=1)


async def test_nobody_with_a_manager_lists_themselves(
    session, tenant, legal_entity, location, hr_user
):
    await _general_shift(session, hr_user)
    boss, _boss_login = await _person(
        session, tenant, legal_entity, location, code="CEO1", role=UserRole.EMPLOYEE
    )
    admin, admin_login = await _person(
        session, tenant, legal_entity, location, code="ADM1", role=UserRole.ADMIN, manager=boss
    )
    top, top_login = await _person(
        session, tenant, legal_entity, location, code="TOP1", role=UserRole.ADMIN
    )
    first, _yesterday, _today = await _window(session, hr_user)

    with pytest.raises(HTTPException) as own:
        await setup.add_punch_exemption(
            session, admin_login, PunchExemptionCreate(employee_id=admin.id, effective_from=first)
        )
    assert own.value.status_code == 403
    # Another admin may; so may an admin with nobody above them, for themselves.
    by_other = await setup.add_punch_exemption(
        session, top_login, PunchExemptionCreate(employee_id=admin.id, effective_from=first)
    )
    assert by_other.employee_id == admin.id
    mine = await setup.add_punch_exemption(
        session, top_login, PunchExemptionCreate(employee_id=top.id, effective_from=first)
    )
    assert mine.employee_id == top.id
    # And they cannot end or delete their own entry either.
    with pytest.raises(HTTPException) as end_own:
        await setup.end_punch_exemption(
            session, admin_login, by_other.id, PunchExemptionEnd(effective_to=first)
        )
    assert end_own.value.status_code == 403


async def test_another_workspace_cannot_see_or_change_the_list(
    session, hr_user, other_hr_user, director
):
    person, _login = director
    first, _yesterday, _today = await _window(session, hr_user)
    added = await setup.add_punch_exemption(
        session, hr_user, PunchExemptionCreate(employee_id=person.id, effective_from=first)
    )
    assert (await setup.list_punch_exemptions(session, other_hr_user)).rows == []
    for attempt in (
        setup.end_punch_exemption(
            session, other_hr_user, added.id, PunchExemptionEnd(effective_to=first)
        ),
        setup.delete_punch_exemption(session, other_hr_user, added.id),
        setup.add_punch_exemption(
            session,
            other_hr_user,
            PunchExemptionCreate(employee_id=person.id, effective_from=first),
        ),
    ):
        with pytest.raises(HTTPException) as refused:
            await attempt
        assert refused.value.status_code == 404


async def test_only_an_admin_changes_the_list_through_the_api(
    session, tenant, legal_entity, location, hr_user, director
):
    person, _login = director
    _sub, sub_login = await _person(
        session, tenant, legal_entity, location, code="SUB1", role=UserRole.SUB_ADMIN
    )
    _plain, plain_login = await _person(
        session, tenant, legal_entity, location, code="EMP9", role=UserRole.EMPLOYEE
    )
    first, _yesterday, _today = await _window(session, hr_user)

    async def request_session():
        yield session

    caller: dict[str, User] = {}
    app.dependency_overrides[get_session] = request_session
    app.dependency_overrides[get_current_user] = lambda: caller["user"]
    body = {"employee_id": str(person.id), "effective_from": first.isoformat()}
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            caller["user"] = plain_login
            assert (await client.get("/api/v1/attendance/exemptions")).status_code == 403
            caller["user"] = sub_login
            assert (await client.get("/api/v1/attendance/exemptions")).status_code == 200
            refused = await client.post("/api/v1/attendance/exemptions", json=body)
            assert refused.status_code == 403

            caller["user"] = hr_user
            bad = await client.post(
                "/api/v1/attendance/exemptions",
                json={**body, "effective_to": (first - timedelta(days=1)).isoformat()},
            )
            assert bad.status_code == 422
            extra = await client.post(
                "/api/v1/attendance/exemptions", json={**body, "tenant_id": "x"}
            )
            assert extra.status_code == 422
            long_reason = await client.post(
                "/api/v1/attendance/exemptions", json={**body, "reason": "x" * 161}
            )
            assert long_reason.status_code == 422

            made = await client.post("/api/v1/attendance/exemptions", json=body)
            assert made.status_code == 201, made.text
            entry = made.json()
            twice = await client.post("/api/v1/attendance/exemptions", json=body)
            assert twice.status_code == 409

            caller["user"] = sub_login
            ending = await client.post(
                f"/api/v1/attendance/exemptions/{entry['id']}/end",
                json={"effective_to": first.isoformat()},
            )
            assert ending.status_code == 403
            gone = await client.delete(f"/api/v1/attendance/exemptions/{entry['id']}")
            assert gone.status_code == 403

            caller["user"] = hr_user
            gone = await client.delete(f"/api/v1/attendance/exemptions/{entry['id']}")
            assert gone.status_code == 204
            listed = (await client.get("/api/v1/attendance/exemptions")).json()
            assert listed["rows"] == []
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_current_user, None)
