"""Deciding several attendance requests at once (Attendance review → Requests).

What these hold, against a real database and a session set up as the API's is
(no autoflush):

- every request ticked is decided, its day recomputed, its audit row written
  and its person told — by the delivery job, not while the approver waits;
- one that cannot be decided is left exactly as it was and says why, and the
  rest still go through;
- the rules are the single decision's: only who may decide one, never your own,
  never another company's, a reason to reject, not inside a locked period;
- a chain with another step moves to it rather than being approved outright;
- the same request is never decided twice, even when Approve is pressed in two
  windows at once.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import areas
from app.core.deps import get_current_user
from app.db.session import get_session
from app.main import app
from app.models.attendance import (
    AttendanceDay,
    AttendanceRegularisation,
    AttendanceStatus,
    RegularisationStatus,
)
from app.models.audit import AuditAction, AuditLog
from app.models.notifications import Channel, Notification, NotificationStatus
from app.models.user import UserRole
from app.services.approvals import rules
from app.services.attendance import review
from app.services.attendance import service as attendance_service
from tests.integration.conftest import requires_db
from tests.integration.test_attendance_w7_flow import _general_shift, _person

pytestmark = requires_db

#: Monday to Friday of one week, and the Monday after in the next month's lock.
WEEK = [date(2026, 4, day) for day in (6, 7, 8, 9, 10)]
LOCKED_DAY = date(2026, 3, 30)
DECIDED = "attendance.regularisation.decided"


@pytest.fixture
async def org(session, tenant, hr_user, legal_entity, location):
    """A director above a manager above two people; everybody on one shift."""
    director, director_user = await _person(
        session, tenant, legal_entity, location, code="DIR1", role=UserRole.EMPLOYEE
    )
    manager, manager_user = await _person(
        session,
        tenant,
        legal_entity,
        location,
        code="MGR1",
        role=UserRole.EMPLOYEE,
        manager=director,
    )
    asha, asha_user = await _person(
        session,
        tenant,
        legal_entity,
        location,
        code="EMP1",
        role=UserRole.EMPLOYEE,
        manager=manager,
    )
    ravi, ravi_user = await _person(
        session,
        tenant,
        legal_entity,
        location,
        code="EMP2",
        role=UserRole.EMPLOYEE,
        manager=manager,
    )
    _outsider, outsider_user = await _person(
        session, tenant, legal_entity, location, code="OUT1", role=UserRole.EMPLOYEE
    )
    await _general_shift(session, hr_user)
    await attendance_service.recompute_range(
        session, hr_user, employee_ids=[asha.id, ravi.id, manager.id], start=WEEK[0], end=WEEK[-1]
    )
    return {
        "director_user": director_user,
        "manager": manager,
        "manager_user": manager_user,
        "asha": asha,
        "asha_user": asha_user,
        "ravi": ravi,
        "ravi_user": ravi_user,
        "outsider_user": outsider_user,
    }


@pytest.fixture
def api_session(engine):
    """Sessions set up as the API's are: the tests' own flushes by itself."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)


async def _ask(session, employee, user, day: date) -> uuid.UUID:
    row = await attendance_service.raise_regularisation(
        session,
        user,
        employee_id=employee.id,
        attendance_date=day,
        requested_status=AttendanceStatus.PRESENT,
        reason="The login was not available",
    )
    return row.id


async def _status(session, regularisation_id: uuid.UUID) -> RegularisationStatus:
    return await session.scalar(
        select(AttendanceRegularisation.status).where(
            AttendanceRegularisation.id == regularisation_id
        )
    )


async def _day(session, employee, day: date) -> AttendanceStatus | None:
    return await session.scalar(
        select(AttendanceDay.status).where(
            AttendanceDay.employee_id == employee.id, AttendanceDay.attendance_date == day
        )
    )


async def _audited(session, regularisation_id: uuid.UUID, action: AuditAction) -> int:
    return await session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.entity_type == "attendance_regularisation",
            AuditLog.entity_id == regularisation_id,
            AuditLog.action == action,
        )
    )


async def _told(session, user) -> list[Notification]:
    return list(
        (
            await session.scalars(
                select(Notification).where(
                    Notification.event_key == DECIDED,
                    Notification.recipient_user_id == user.id,
                )
            )
        ).all()
    )


async def test_every_request_ticked_is_approved_and_its_day_recomputed(session, api_session, org):
    ids = [await _ask(session, org["asha"], org["asha_user"], day) for day in WEEK]
    ids.append(await _ask(session, org["ravi"], org["ravi_user"], WEEK[0]))
    assert await _day(session, org["asha"], WEEK[0]) is AttendanceStatus.ABSENT

    async with api_session() as fresh:
        outcomes = await attendance_service.decide_regularisations(
            fresh, org["manager_user"], ids, approve=True
        )

    assert [(o.id, o.outcome, o.detail) for o in outcomes] == [(i, "approved", None) for i in ids]
    async with api_session() as check:
        for regularisation_id in ids:
            assert await _status(check, regularisation_id) is RegularisationStatus.APPROVED
            assert await _audited(check, regularisation_id, AuditAction.APPROVE) == 1
        for day in WEEK:
            assert await _day(check, org["asha"], day) is AttendanceStatus.PRESENT
        assert await _day(check, org["ravi"], WEEK[0]) is AttendanceStatus.PRESENT
        assert await review.pending_regularisations(check, org["manager_user"]) == []


async def test_people_are_told_by_the_delivery_job_not_while_the_approver_waits(
    session, api_session, org
):
    regularisation_id = await _ask(session, org["asha"], org["asha_user"], WEEK[0])
    async with api_session() as fresh:
        await attendance_service.decide_regularisations(
            fresh, org["manager_user"], [regularisation_id], approve=False, note="Apply for leave"
        )
    async with api_session() as check:
        told = await _told(check, org["asha_user"])
    assert told
    assert any(notice.channel is not Channel.IN_APP for notice in told)
    for notice in told:
        assert "Apply for leave" in notice.rendered_body
        if notice.channel is Channel.IN_APP:
            # Our own table, nothing to wait on: in the bell with the decision.
            assert notice.status is NotificationStatus.DELIVERED
            continue
        # Email and the rest wait with a time to go (or are held by the
        # company's quiet hours): never sent while the approver waits.
        assert notice.status in (NotificationStatus.QUEUED, NotificationStatus.DEFERRED)
        assert notice.next_attempt_at is not None


async def test_one_reason_rejects_them_all_and_the_days_stay_as_they_were(
    session, api_session, org
):
    ids = [await _ask(session, org["asha"], org["asha_user"], day) for day in WEEK[:3]]
    async with api_session() as fresh:
        outcomes = await attendance_service.decide_regularisations(
            fresh, org["manager_user"], ids, approve=False, note="  No badge entry that day  "
        )
    assert [o.outcome for o in outcomes] == ["rejected"] * 3
    async with api_session() as check:
        rows = (
            await check.scalars(
                select(AttendanceRegularisation).where(AttendanceRegularisation.id.in_(ids))
            )
        ).all()
        assert {row.status for row in rows} == {RegularisationStatus.REJECTED}
        assert {row.decision_note for row in rows} == {"No badge entry that day"}
        for day in WEEK[:3]:
            assert await _day(check, org["asha"], day) is AttendanceStatus.ABSENT


async def test_one_that_cannot_be_decided_is_left_alone_and_the_rest_go_through(
    session, api_session, hr_user, org
):
    locked = await _ask(session, org["asha"], org["asha_user"], LOCKED_DAY)
    decided = await _ask(session, org["asha"], org["asha_user"], WEEK[0])
    fine = await _ask(session, org["ravi"], org["ravi_user"], WEEK[0])
    await attendance_service.decide_regularisation(
        session, org["manager_user"], decided, approve=False, note="Already answered"
    )
    await attendance_service.lock_period(session, hr_user, date(2026, 3, 1), date(2026, 3, 31))

    async with api_session() as fresh:
        outcomes = await attendance_service.decide_regularisations(
            fresh, org["manager_user"], [locked, decided, fine], approve=True
        )

    by_id = {o.id: o for o in outcomes}
    assert by_id[locked].outcome == "failed"
    assert "locked for payroll" in by_id[locked].detail
    assert by_id[decided].outcome == "failed"
    assert "already rejected" in by_id[decided].detail
    assert by_id[fine].outcome == "approved"
    async with api_session() as check:
        assert await _status(check, locked) is RegularisationStatus.PENDING
        assert await _audited(check, locked, AuditAction.APPROVE) == 0
        assert await _status(check, decided) is RegularisationStatus.REJECTED
        assert await _status(check, fine) is RegularisationStatus.APPROVED

    # Rejecting changes no paid day, so the lock does not stop it.
    async with api_session() as fresh:
        outcomes = await attendance_service.decide_regularisations(
            fresh, org["manager_user"], [locked], approve=False, note="That month is paid"
        )
    assert [o.outcome for o in outcomes] == ["rejected"]


async def test_one_refused_after_it_was_written_is_undone_by_itself(
    session, api_session, org, monkeypatch
):
    """The recompute can refuse after the decision and its audit row are written."""
    ids = [
        await _ask(session, org["ravi"], org["ravi_user"], WEEK[0]),
        await _ask(session, org["asha"], org["asha_user"], WEEK[0]),
        await _ask(session, org["ravi"], org["ravi_user"], WEEK[1]),
    ]
    asha_id = org["asha"].id
    real = attendance_service.recompute_range

    async def refuses_asha(session, user, *, employee_ids, **kwargs):
        if employee_ids == [asha_id]:
            raise HTTPException(status_code=409, detail="That day cannot be worked out.")
        return await real(session, user, employee_ids=employee_ids, **kwargs)

    monkeypatch.setattr(attendance_service, "recompute_range", refuses_asha)
    async with api_session() as fresh:
        outcomes = await attendance_service.decide_regularisations(
            fresh, org["manager_user"], ids, approve=True
        )

    assert [o.outcome for o in outcomes] == ["approved", "failed", "approved"]
    assert outcomes[1].detail == "That day cannot be worked out."
    async with api_session() as check:
        assert await _status(check, ids[1]) is RegularisationStatus.PENDING
        assert await _audited(check, ids[1], AuditAction.APPROVE) == 0
        assert await _told(check, org["asha_user"]) == []
        assert await _day(check, org["asha"], WEEK[0]) is AttendanceStatus.ABSENT
        for regularisation_id in (ids[0], ids[2]):
            assert await _status(check, regularisation_id) is RegularisationStatus.APPROVED
            assert await _audited(check, regularisation_id, AuditAction.APPROVE) == 1


async def test_a_chain_with_another_step_moves_to_it(session, api_session, hr_user, org):
    await rules.create_rule(
        session,
        hr_user,
        {
            "process": "regularisation",
            "name": "Two to sign",
            "priority": 10,
            "steps": [{"kind": "line_manager"}, {"kind": "skip_level"}],
        },
    )
    await session.commit()
    ids = [await _ask(session, org["asha"], org["asha_user"], day) for day in WEEK[:2]]

    async with api_session() as fresh:
        outcomes = await attendance_service.decide_regularisations(
            fresh, org["manager_user"], ids, approve=True
        )
    assert [o.outcome for o in outcomes] == ["advanced", "advanced"]
    async with api_session() as check:
        for regularisation_id in ids:
            assert await _status(check, regularisation_id) is RegularisationStatus.PENDING
        assert await _day(check, org["asha"], WEEK[0]) is AttendanceStatus.ABSENT
        assert await review.pending_regularisations(check, org["manager_user"]) == []
        waiting = await review.pending_regularisations(check, org["director_user"])
        assert {item.id for item in waiting} == set(ids)

    # The manager's part is done: a second go is refused, one by one.
    async with api_session() as fresh:
        again = await attendance_service.decide_regularisations(
            fresh, org["manager_user"], ids, approve=True
        )
    assert [o.outcome for o in again] == ["failed", "failed"]
    async with api_session() as fresh:
        final = await attendance_service.decide_regularisations(
            fresh, org["director_user"], ids, approve=True
        )
    assert [o.outcome for o in final] == ["approved", "approved"]
    async with api_session() as check:
        assert await _day(check, org["asha"], WEEK[0]) is AttendanceStatus.PRESENT


async def test_only_those_who_may_decide_one_may_decide_many(
    session, api_session, other_hr_user, org
):
    theirs = await _ask(session, org["asha"], org["asha_user"], WEEK[0])
    managers_own = await _ask(session, org["manager"], org["manager_user"], WEEK[0])

    async with api_session() as fresh:
        outcomes = await attendance_service.decide_regularisations(
            fresh, org["outsider_user"], [theirs], approve=True
        )
    assert outcomes[0].outcome == "failed"
    assert "waiting on" in outcomes[0].detail

    # Another company's admin learns nothing, not even that it exists.
    async with api_session() as fresh:
        outcomes = await attendance_service.decide_regularisations(
            fresh, other_hr_user, [theirs, uuid.uuid4()], approve=True
        )
    assert [(o.outcome, o.detail) for o in outcomes] == [
        ("failed", "Regularisation not found"),
        ("failed", "Regularisation not found"),
    ]
    async with api_session() as check:
        assert await _status(check, theirs) is RegularisationStatus.PENDING

    # Select all, with the manager's own among them: it is the one left.
    async with api_session() as fresh:
        outcomes = await attendance_service.decide_regularisations(
            fresh, org["manager_user"], [managers_own, theirs], approve=True
        )
    assert [o.outcome for o in outcomes] == ["failed", "approved"]
    assert "own" in outcomes[0].detail

    # It is the manager's own manager who decides it.
    async with api_session() as fresh:
        outcomes = await attendance_service.decide_regularisations(
            fresh, org["director_user"], [managers_own], approve=True
        )
    assert [o.outcome for o in outcomes] == ["approved"]


async def test_the_same_request_is_never_decided_twice(session, api_session, org):
    ids = [await _ask(session, org["asha"], org["asha_user"], day) for day in WEEK[:2]]

    async def decide(user, order):
        async with api_session() as fresh:
            return await attendance_service.decide_regularisations(fresh, user, order, approve=True)

    # Approve pressed in two windows at the same moment; one list even names one twice.
    both = await asyncio.gather(
        decide(org["manager_user"], [ids[0], ids[1], ids[0]]),
        decide(org["manager_user"], [ids[1], ids[0]]),
    )
    assert [len(outcomes) for outcomes in both] == [2, 2]
    assert sorted(o.outcome for outcomes in both for o in outcomes) == [
        "approved",
        "approved",
        "failed",
        "failed",
    ]
    async with api_session() as check:
        for regularisation_id in ids:
            assert await _audited(check, regularisation_id, AuditAction.APPROVE) == 1


async def test_the_endpoint_checks_the_list_and_the_reason(session, api_session, org):
    ids = [await _ask(session, org["asha"], org["asha_user"], day) for day in WEEK[:2]]
    url = "/api/v1/attendance/regularisations/decide"

    async def request_session():
        async with api_session() as fresh:
            yield fresh

    app.dependency_overrides[get_session] = request_session
    app.dependency_overrides[get_current_user] = lambda: org["manager_user"]
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

            async def send(**body):
                return await client.post(url, json=body)

            one = [str(ids[0])]
            assert (await send(regularisation_ids=[], approve=True)).status_code == 422
            many = [str(uuid.uuid4()) for _ in range(51)]
            assert (await send(regularisation_ids=many, approve=True)).status_code == 422
            assert (await send(regularisation_ids=["nope"], approve=True)).status_code == 422
            assert (await send(regularisation_ids=one, approve=False)).status_code == 422
            blank = await send(regularisation_ids=one, approve=False, note="   ")
            assert blank.status_code == 422
            assert "Say why" in blank.json()["detail"]
            too_long = await send(regularisation_ids=one, approve=False, note="x" * 1001)
            assert too_long.status_code == 422

            done = await send(regularisation_ids=[str(i) for i in ids], approve=True)
            assert done.status_code == 200
            assert done.json() == [
                {"id": str(i), "outcome": "approved", "detail": None} for i in ids
            ]
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_current_user, None)


def test_a_sub_admin_needs_the_right_to_approve():
    path = "/api/v1/attendance/regularisations/decide"
    assert areas.area_for_path(path) == "time"
    assert areas.required_right("POST", path) == "can_approve"
