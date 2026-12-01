"""Leave, comp-off and attendance corrections wait on the manager, and on nobody else.

Being an admin or a sub-admin is not a way to decide a waiting request, or to
see one. HR marks attendance directly, which settles a correction waiting on
that day; sees a request once it is decided; and takes over only what nobody
else can decide, so that no request waits forever.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import hr_scope
from app.models.attendance import (
    AttendanceDay,
    AttendanceRegularisation,
    AttendanceStatus,
    RegularisationStatus,
)
from app.models.employee import Employee, EmploymentStatus
from app.models.leave import LeavePolicy, LeaveRequest, LeaveRequestStatus, LeaveType
from app.models.org import LegalEntity, Location
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.schemas.attendance import ShiftCreate
from app.schemas.leave import CompOffCreate, LeaveRequestCreate, LeaveTypeCreate
from app.services import employee_timeline, integrations
from app.services.approvals import rules
from app.services.approvals import service as approvals
from app.services.attendance import review
from app.services.attendance import service as attendance
from app.services.attendance import setup as attendance_setup
from app.services.autonomy import service as autonomy
from app.services.grounding import service as grounding
from app.services.leave import attachments, comp_off
from app.services.leave import service as leave
from app.services.reporting import library
from app.services.reporting import service as reports
from app.services.reporting.compiler import Definition, Selection
from tests.integration import platform_support
from tests.integration.conftest import as_caller, requires_db

pytestmark = requires_db

client = platform_support.client

TODAY = datetime.now(UTC).date()


def _weekday_before(day: date) -> date:
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


#: A working day for leave, an earlier one for a correction, and a worked Saturday.
LEAVE_DAY = _weekday_before(TODAY)
FIX_DAY = _weekday_before(LEAVE_DAY)
SATURDAY = TODAY - timedelta(days=(TODAY.weekday() - 5) % 7 or 7)


class Org:
    """One manager with one report, and the HR people who are not part of it."""

    tenant: Tenant
    entity: LegalEntity
    location: Location
    session: AsyncSession
    leave_type: LeaveType

    async def person(
        self, code: str, role: UserRole = UserRole.EMPLOYEE, manager: User | None = None
    ) -> User:
        record = Employee(
            tenant_id=self.tenant.id,
            employee_code=code,
            first_name=code.title(),
            work_email=f"{code.lower()}@acme.test",
            legal_entity_id=self.entity.id,
            location_id=self.location.id,
            manager_id=manager.employee_id if manager else None,
            status=EmploymentStatus.ACTIVE,
            date_of_joining=date(2020, 1, 1),
        )
        self.session.add(record)
        await self.session.flush()
        login = User(
            tenant_id=self.tenant.id,
            email=f"{code.lower()}@acme.test",
            password_hash="not-a-real-hash",
            full_name=code.title(),
            role=role,
            is_active=True,
            employee_id=record.id,
        )
        self.session.add(login)
        await self.session.commit()
        await self.session.refresh(login)
        return login

    async def ask_leave(self, who: User, day: date = LEAVE_DAY) -> uuid.UUID:
        created = await leave.apply(
            self.session,
            who,
            LeaveRequestCreate(
                leave_type_id=self.leave_type.id, start_date=day, end_date=day, reason="Unwell"
            ),
        )
        assert created.status is LeaveRequestStatus.PENDING
        return created.id

    async def ask_fix(self, who: User, day: date = FIX_DAY) -> AttendanceRegularisation:
        asked = await attendance.raise_regularisation(
            self.session,
            who,
            employee_id=who.employee_id,
            attendance_date=day,
            requested_status=AttendanceStatus.PRESENT,
            reason="Forgot to punch",
        )
        assert asked.status is RegularisationStatus.PENDING
        return asked

    async def ask_comp_off(self, who: User) -> uuid.UUID:
        claim = await comp_off.create(
            self.session, who, CompOffCreate(worked_date=SATURDAY, reason="Release weekend")
        )
        return claim.id


@pytest.fixture
async def org(session: AsyncSession, tenant: Tenant, legal_entity: LegalEntity, location: Location):
    made = Org()
    made.session, made.tenant = session, tenant
    made.entity, made.location = legal_entity, location
    made.admin = await made.person("ADMIN", UserRole.ADMIN)
    made.sub = await made.person("SUB", UserRole.SUB_ADMIN)
    made.boss = await as_caller(session, await made.person("BOSS"))
    made.meera = await made.person("MEERA", manager=made.boss)
    await as_caller(session, made.boss)
    await attendance_setup.create_shift(
        session,
        made.admin,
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
    made.leave_type = LeaveType(tenant_id=tenant.id, name="Leave", code="LV")
    session.add(made.leave_type)
    await session.flush()
    session.add(
        LeavePolicy(
            tenant_id=tenant.id,
            leave_type_id=made.leave_type.id,
            name="Everyone",
            annual_quota_days=Decimal(24),
            accrual_frequency="annual",
            effective_from=date(2020, 1, 1),
        )
    )
    await session.commit()
    await leave.create_type(
        session, made.admin, LeaveTypeCreate(name="Comp Off", code="CO", is_comp_off=True)
    )
    yield made
    hr_scope.set_scope(None)


async def _refused(call) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        await call
    assert caught.value.status_code == 403
    return caught.value


async def _inbox(session: AsyncSession, user: User) -> set[str]:
    return {str(item.id) for item in (await approvals.inbox(session, user)).items}


async def _leave_ids(session: AsyncSession, user: User, **filters) -> set[uuid.UUID]:
    rows, total = await leave.list_requests(
        session,
        user,
        **{
            "employee_id": None,
            "request_status": None,
            "page": 1,
            "page_size": 50,
            **filters,
        },
    )
    assert total == len(rows), "the count must not give away what the list hides"
    return {row.id for row in rows}


# ── Attendance corrections ──────────────────────────────────────────────────


@pytest.mark.parametrize("who", ["admin", "sub"])
async def test_hr_neither_sees_nor_decides_a_waiting_correction(session, org, who) -> None:
    hr = getattr(org, who)
    asked = await org.ask_fix(org.meera)
    meera = org.meera.employee_id

    assert str(asked.id) not in await _inbox(session, hr)
    assert await review.pending_regularisations(session, hr) == []
    assert await review.list_regularisations(session, hr, employee_id=meera) == []
    events = await employee_timeline.timeline(session, hr, meera)
    assert "Forgot to punch" not in str(events)

    for approve in (True, False):
        error = await _refused(
            attendance.decide_regularisation(
                session, hr, asked.id, approve=approve, note="HR deciding"
            )
        )
        assert "HR" not in error.detail
    outcomes = await attendance.decide_regularisations(session, hr, [asked.id], approve=True)
    assert [o.outcome for o in outcomes] == ["failed"]
    await session.refresh(asked)
    assert asked.status is RegularisationStatus.PENDING

    # The manager sees it and decides it; then HR sees the record of it.
    assert str(asked.id) in await _inbox(session, org.boss)
    assert [i.id for i in await review.pending_regularisations(session, org.boss)] == [asked.id]
    decided = await attendance.decide_regularisation(session, org.boss, asked.id, approve=True)
    assert decided.status is RegularisationStatus.APPROVED
    seen = await review.list_regularisations(session, hr, employee_id=meera)
    assert [row.id for row in seen] == [asked.id]


async def test_the_exceptions_report_never_tells_hr_none_was_raised(session, org) -> None:
    """Saying "none" where one is hidden would be wrong, and would tell them apart."""
    await attendance.recompute_range(
        session,
        org.admin,
        employee_ids=[org.meera.employee_id],
        start=FIX_DAY,
        end=LEAVE_DAY,
    )
    await org.ask_fix(org.meera)

    async def flags(user: User) -> dict[date, bool | None]:
        report = await review.exceptions_report(session, user, start=FIX_DAY, end=LEAVE_DAY)
        return {
            e.attendance_date: e.has_pending_regularisation
            for e in report.exceptions
            if e.employee_id == org.meera.employee_id
        }

    assert await flags(org.admin) == {FIX_DAY: None, LEAVE_DAY: None}
    assert await flags(org.boss) == {FIX_DAY: True, LEAVE_DAY: False}


async def test_hr_still_marks_the_day_over_a_request_it_cannot_see(session, org) -> None:
    asked = await org.ask_fix(org.meera)

    marked = await attendance.raise_regularisation(
        session,
        org.admin,
        employee_id=org.meera.employee_id,
        attendance_date=FIX_DAY,
        requested_status=AttendanceStatus.HALF_DAY,
        reason="Marked half day manually by HR",
    )

    assert marked.status is RegularisationStatus.APPROVED
    day = await session.scalar(
        select(AttendanceDay).where(
            AttendanceDay.employee_id == org.meera.employee_id,
            AttendanceDay.attendance_date == FIX_DAY,
        )
    )
    assert day.status is AttendanceStatus.HALF_DAY
    await session.refresh(asked)
    assert asked.status is RegularisationStatus.CANCELLED
    with pytest.raises(HTTPException) as late:
        await attendance.decide_regularisation(session, org.boss, asked.id, approve=True)
    assert late.value.status_code == 409


async def test_a_manual_mark_stands_when_leave_is_approved_afterwards(session, org) -> None:
    request_id = await org.ask_leave(org.meera)
    await attendance.raise_regularisation(
        session,
        org.admin,
        employee_id=org.meera.employee_id,
        attendance_date=LEAVE_DAY,
        requested_status=AttendanceStatus.PRESENT,
        reason="Was in the office",
    )
    await leave.decide(session, org.boss, request_id, approve=True, note=None)
    day = await session.scalar(
        select(AttendanceDay).where(
            AttendanceDay.employee_id == org.meera.employee_id,
            AttendanceDay.attendance_date == LEAVE_DAY,
        )
    )
    await session.refresh(day)
    assert day.status is AttendanceStatus.PRESENT


async def test_an_older_correction_with_no_chain_is_the_direct_managers(session, org) -> None:
    director = await org.person("DIR")
    boss_record = await session.get(Employee, org.boss.employee_id)
    boss_record.manager_id = director.employee_id
    asked = await org.ask_fix(org.meera)
    asked.approval_chain = []
    await session.commit()
    await as_caller(session, director)

    for other in (org.admin, org.sub, director):
        assert await review.pending_regularisations(session, other) == []
        await _refused(attendance.decide_regularisation(session, other, asked.id, approve=True))
    assert [i.id for i in await review.pending_regularisations(session, org.boss)] == [asked.id]
    decided = await attendance.decide_regularisation(session, org.boss, asked.id, approve=True)
    assert decided.status is RegularisationStatus.APPROVED


async def test_hr_cannot_approve_one_through_an_agent_proposal(session, org) -> None:
    asked = await org.ask_fix(org.meera)
    with pytest.raises(HTTPException) as refused:
        proposal = await autonomy.propose(
            session,
            org.admin,
            action_key="attendance.regularise_missing_punch",
            subject_type="attendance_regularisation",
            subject_id=asked.id,
            proposed_change={"status": "approved"},
            previous_state={"status": "pending"},
            reasoning="Badge log shows the person on site all day.",
            citations=("attendance_punches:p1",),
            confidence=0.9,
        )
        await autonomy.decide_proposal(session, org.admin, proposal_id=proposal.id, approve=True)
    assert refused.value.status_code == 403
    await session.rollback()
    await session.refresh(asked)
    assert asked.status is RegularisationStatus.PENDING


# ── Leave ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", ["admin", "sub"])
async def test_hr_neither_sees_nor_decides_waiting_leave(session, org, who, monkeypatch) -> None:
    hr = getattr(org, who)
    meera = org.meera.employee_id
    request_id = await org.ask_leave(org.meera)
    row = await session.get(LeaveRequest, request_id)
    row.document_url = f"{org.tenant.id}/leave-docs/{'a' * 32}.pdf"
    await session.commit()

    async def stored(_key: str):
        return "application/pdf", b"%PDF-"

    monkeypatch.setattr(attachments, "read", stored)

    async def seen_by(user: User) -> dict[str, bool]:
        period = await review.my_period(
            session, user, employee_id=meera, start=LEAVE_DAY, end=LEAVE_DAY
        )
        out = await leave.who_is_out(session, user, start=LEAVE_DAY, end=LEAVE_DAY)
        return {
            "list": request_id in await _leave_ids(session, user),
            "of that person": request_id in await _leave_ids(session, user, employee_id=meera),
            "calendar": bool(period.leaves),
            "day tag": any(tag.tag == "unapproved_leave" for tag in period.day_tags),
            "who is out": any(entry.employee_id == meera for entry in out),
        }

    pending = {"request_status": LeaveRequestStatus.PENDING}
    assert not any((await seen_by(hr)).values()), await seen_by(hr)
    assert await _leave_ids(session, hr, **pending) == set()
    assert str(request_id) not in await _inbox(session, hr)
    timeline = await employee_timeline.timeline(session, hr, meera, modules={"leave"})
    assert timeline["events"] == []
    with pytest.raises(HTTPException) as no_file:
        await leave.document(session, hr, request_id)
    assert no_file.value.status_code == 404

    for approve in (True, False):
        await _refused(leave.decide(session, hr, request_id, approve=approve, note="HR deciding"))
    await _refused(leave.cancel(session, hr, request_id))
    await session.refresh(row)
    assert row.status is LeaveRequestStatus.PENDING

    # Everything the manager needs is there, the document included.
    boss_sees = await seen_by(org.boss)
    assert all(boss_sees.values()), boss_sees
    assert await _leave_ids(session, org.boss, **pending) == {request_id}
    assert str(request_id) in await _inbox(session, org.boss)
    _, _, data = await leave.document(session, org.boss, request_id)
    assert data == b"%PDF-"
    await leave.decide(session, org.boss, request_id, approve=True, note=None)

    # Decided, it is a record: HR sees it, and can still cancel taken leave.
    assert request_id in await _leave_ids(session, hr)
    cancelled = await leave.cancel(session, hr, request_id)
    assert cancelled.status is LeaveRequestStatus.CANCELLED


async def test_people_see_and_withdraw_their_own_hr_included(session, org) -> None:
    """An admin is an employee too: their own request is theirs, and their manager's."""
    record = await session.get(Employee, org.admin.employee_id)
    record.manager_id = org.boss.employee_id
    await session.commit()
    own_leave = await org.ask_leave(org.admin)
    own_fix = await org.ask_fix(org.admin)

    assert own_leave in await _leave_ids(session, org.admin)
    mine = await review.list_regularisations(session, org.admin, employee_id=org.admin.employee_id)
    assert [row.id for row in mine] == [own_fix.id]
    await _refused(leave.decide(session, org.admin, own_leave, approve=True, note=None))
    await _refused(attendance.decide_regularisation(session, org.admin, own_fix.id, approve=True))
    # Another admin is no closer to it.
    assert own_leave not in await _leave_ids(session, org.sub)
    withdrawn = await leave.cancel(session, org.admin, own_leave)
    assert withdrawn.status is LeaveRequestStatus.CANCELLED


# ── Comp-off ────────────────────────────────────────────────────────────────


async def test_hr_neither_sees_nor_decides_a_waiting_comp_off_claim(session, org) -> None:
    claim_id = await org.ask_comp_off(org.meera)

    async def listed(user: User) -> bool:
        rows = await comp_off.list_claims(session, user, employee_id=None, mine_only=False)
        return claim_id in {row.id for row in rows}

    for hr in (org.admin, org.sub):
        assert not await listed(hr)
        assert await comp_off.approvals(session, hr) == []
        assert str(claim_id) not in await _inbox(session, hr)
        await _refused(comp_off.decide(session, hr, claim_id, approve=True, note=None))
        await _refused(comp_off.cancel(session, hr, claim_id))

    assert await listed(org.meera) and await listed(org.boss)
    await comp_off.decide(session, org.boss, claim_id, approve=True, note=None)
    assert await listed(org.admin)


# ── Who does get them ───────────────────────────────────────────────────────


async def test_an_admin_who_is_the_manager_decides_as_the_manager(session, org) -> None:
    asha = await org.person("ASHA", manager=org.admin)
    await as_caller(session, org.admin)
    request_id = await org.ask_leave(asha)
    asked = await org.ask_fix(asha)

    assert {str(request_id), str(asked.id)} <= await _inbox(session, org.admin)
    assert request_id in await _leave_ids(session, org.admin)
    assert await _leave_ids(session, org.sub) == set()
    await _refused(leave.decide(session, org.sub, request_id, approve=True, note=None))
    await leave.decide(session, org.admin, request_id, approve=True, note=None)
    await attendance.decide_regularisation(session, org.admin, asked.id, approve=True)


async def test_a_stand_in_the_manager_chose_decides(session, org) -> None:
    deputy = await org.person("DEPUTY")
    request_id = await org.ask_leave(org.meera)
    asked = await org.ask_fix(org.meera)
    await rules.create_delegation(
        session,
        org.boss,
        to_user_id=deputy.id,
        starts_on=TODAY - timedelta(days=1),
        ends_on=TODAY + timedelta(days=5),
        reason="On leave",
    )
    await session.commit()

    assert {str(request_id), str(asked.id)} <= await _inbox(session, deputy)
    assert not {str(request_id), str(asked.id)} & await _inbox(session, org.admin)
    await attendance.decide_regularisation(session, deputy, asked.id, approve=True)
    await leave.decide(session, deputy, request_id, approve=True, note=None)


@pytest.mark.parametrize("why", ["no manager", "has left", "cannot sign in"])
async def test_hr_takes_over_only_what_nobody_else_can_decide(session, org, why) -> None:
    asker = await org.person("LONER") if why == "no manager" else org.meera
    request_id = await org.ask_leave(asker)
    asked = await org.ask_fix(asker)
    claim_id = await org.ask_comp_off(asker)
    if why == "has left":
        (await session.get(Employee, org.boss.employee_id)).status = EmploymentStatus.EXITED
    elif why == "cannot sign in":
        org.boss.is_active = False
    await session.commit()

    everything = {str(request_id), str(asked.id), str(claim_id)}
    for hr in (org.admin, org.sub):
        assert everything <= await _inbox(session, hr)
        assert request_id in await _leave_ids(session, hr)
        assert [i.id for i in await review.pending_regularisations(session, hr)] == [asked.id]
    await leave.decide(session, org.admin, request_id, approve=True, note=None)
    await attendance.decide_regularisation(session, org.sub, asked.id, approve=True)
    await comp_off.decide(session, org.admin, claim_id, approve=True, note=None)


async def test_a_manager_outside_a_sub_admins_departments_is_still_the_manager(
    session, org
) -> None:
    """A sub-admin covering only Meera's department cannot load her manager's
    record. That must not read as "she has no manager, so it falls to HR"."""
    request_id = await org.ask_leave(org.meera)
    asked = await org.ask_fix(org.meera)
    claim_id = await org.ask_comp_off(org.meera)
    old = await org.ask_fix(org.meera, _weekday_before(FIX_DAY))
    old.approval_chain = []
    await session.commit()
    session.expunge_all()

    hr_scope.set_scope(hr_scope.HrScope(employee_ids=(org.meera.employee_id, org.sub.employee_id)))
    everything = {str(request_id), str(asked.id), str(claim_id), str(old.id)}
    assert not everything & await _inbox(session, org.sub)
    assert await _leave_ids(session, org.sub) == set()
    assert await review.pending_regularisations(session, org.sub) == []
    await _refused(leave.decide(session, org.sub, request_id, approve=True, note=None))
    await _refused(comp_off.decide(session, org.sub, claim_id, approve=True, note=None))
    for correction in (asked.id, old.id):
        await _refused(attendance.decide_regularisation(session, org.sub, correction, approve=True))

    # And leave this sub-admin raises for Meera goes to that manager, not to HR.
    raised = await leave.apply(
        session,
        org.sub,
        LeaveRequestCreate(
            leave_type_id=org.leave_type.id,
            start_date=_weekday_before(FIX_DAY),
            end_date=_weekday_before(FIX_DAY),
            reason="Asked by phone",
            employee_id=org.meera.employee_id,
        ),
    )
    assert [step.approver_name for step in raised.approval_chain] == ["Boss"]


# ── The other ways in ───────────────────────────────────────────────────────


async def test_reports_show_hr_decided_requests_only(session, org) -> None:
    await org.ask_leave(org.meera)
    await org.ask_fix(org.meera)

    async def rows(user: User, entity: str, field: str) -> int:
        result = await reports.run_definition(
            session, user, Definition(entity_key=entity, selections=(Selection(field),))
        )
        return len(result["rows"])

    for entity, field in (
        ("leave_request", "leave_status"),
        ("attendance_regularisation", "correction_status"),
    ):
        assert await rows(org.admin, entity, field) == 0
        assert await rows(org.sub, entity, field) == 0
        assert await rows(org.boss, entity, field) == 1

    def offered(role: str) -> bool:
        return any(s["key"] == "pending_leave_requests" for s in library.starters_for(role))

    assert offered("manager")
    assert not offered("admin") and not offered("sub_admin")


async def test_search_and_the_customer_api_leave_waiting_leave_out(
    session, org, client: httpx.AsyncClient
) -> None:
    request_id = await org.ask_leave(org.meera)
    made = await integrations.create_key(
        session,
        org.admin,
        integrations.ApiKeyIn(name="Payroll sync", scopes=["leave:read"]),
        request=None,
    )

    async def found() -> tuple[bool, bool]:
        answer = await grounding.retrieve(session, org.admin, sources=("leave_requests",))
        listed = await client.get(
            f"/api/v1/ext/leave-requests?from={LEAVE_DAY}&to={LEAVE_DAY}",
            headers={"Authorization": f"Bearer {made['key']}"},
        )
        assert listed.status_code == 200
        return (
            str(request_id) in {r.record_id for r in answer.records},
            str(request_id) in {r["id"] for r in listed.json()},
        )

    assert await found() == (False, False)
    await leave.decide(session, org.boss, request_id, approve=True, note=None)
    assert await found() == (True, True)
