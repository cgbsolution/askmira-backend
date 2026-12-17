"""A joiner's IT tasks go to CGB Helpdesk when it is linked.

* Starting onboarding raises one helpdesk ticket per IT task (laptop, work
  email), as the HR person who started it (signed use=act, create_ticket), each
  in the category its title points to; each IT task carries its own ticket.
* A helpdesk that refuses never stops onboarding: the plan starts, the IT tasks
  say it was not sent, the audit log says why. One refused task does not stop
  the others.
* Without the helpdesk linked, or with no IT tasks, nothing is sent.
* They are raised only once the onboarding is saved: a save that rolls back
  raises nothing, and each task is sent once however often it is committed.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AuditLog,
    Employee,
    OnboardingOwnerType,
    OnboardingTask,
    Tenant,
    UserRole,
)
from app.schemas.onboarding import PlanCreate
from app.services.onboarding import helpdesk_tasks, rules
from app.services.onboarding import service as onboarding
from tests.integration.conftest import requires_db
from tests.integration.platform_support import make_person
from tests.integration.test_helpdesk_link import FakeHelpdesk, _link, desk  # noqa: F401

pytestmark = requires_db


class _Same:
    """The follow-up's own session, in a test: the test's session."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def __call__(self) -> _Same:
        return self

    async def __aenter__(self) -> AsyncSession:
        return self.session

    async def __aexit__(self, *_: object) -> bool:
        return False


@pytest.fixture(autouse=True)
def _own_session(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(helpdesk_tasks, "session_factory", _Same(session))


OPTIONS = {
    "categories": [
        {"name": "Software", "sub_categories": ["Email", "VPN"]},
        {"name": "Hardware", "sub_categories": ["Laptop Issue", "New Laptop"]},
    ]
}


async def _start(session: AsyncSession, tenant: Tenant):
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Priya Hr")
    joiner = await make_person(session, tenant, role=UserRole.EMPLOYEE, name="Arun Joiner")
    employee = await session.get(Employee, joiner.employee_id)
    employee.date_of_joining = rules.india_today()
    await session.commit()
    template = await onboarding.create_standard_template(session, hr)
    await session.commit()
    plan = await onboarding.start_plan(
        session, hr, PlanCreate(employee_id=employee.id, template_id=template.id)
    )
    await session.commit()
    await helpdesk_tasks.drain()
    tasks = (
        await session.scalars(select(OnboardingTask).where(OnboardingTask.plan_id == plan.id))
    ).all()
    it = [t for t in tasks if t.owner_type is OnboardingOwnerType.IT]
    return hr, employee, plan, it


async def test_each_it_task_becomes_its_own_helpdesk_ticket(
    session: AsyncSession,
    tenant: Tenant,
    desk: FakeHelpdesk,  # noqa: F811
) -> None:
    await _link(session, tenant)
    desk.answers[("query", "options")] = OPTIONS
    desk.answers[("act", "create_ticket")] = {"ticket": {"id": "t-1", "ref": "481"}}
    hr, employee, plan, it = await _start(session, tenant)
    assert sorted(t.title for t in it) == ["Create work email", "Provision laptop"]

    sent = [c for c in desk.calls if c["body"]["kind"] == "create_ticket"]
    assert len(sent) == 2, "one ticket per IT task"
    by_task = {}
    for call in sent:
        assert call["use"] == "act"
        assert call["body"]["actor"]["email"] == hr.email
        params = call["body"]["params"]
        assert employee.employee_code in params["subject"]
        by_task[params["subject"].rsplit(": ", 1)[1]] = params

    laptop, email = by_task["Provision laptop"], by_task["Create work email"]
    assert (laptop["category"], laptop["sub_category"]) == ("Hardware", "New Laptop")
    assert (email["category"], email["sub_category"]) == ("Software", "Email")
    assert "Provision laptop" in laptop["description"]
    assert "Create work email" not in laptop["description"], "a ticket is about its own task"
    assert "One of 2 IT tasks" in laptop["description"]
    for task in it:
        assert "In CGB Helpdesk as ticket #481." in (task.description or "")
    summaries = (
        await session.scalars(select(AuditLog.summary).where(AuditLog.entity_id == plan.id))
    ).all()
    assert any("'Provision laptop'" in s and "as ticket #481" in s for s in summaries)
    assert any("'Create work email'" in s and "as ticket #481" in s for s in summaries)


async def test_one_refused_it_task_does_not_stop_the_other(
    session: AsyncSession,
    tenant: Tenant,
    desk: FakeHelpdesk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _link(session, tenant)
    desk.answers[("query", "options")] = OPTIONS
    handler = desk.handler

    def laptop_refused(request: httpx.Request) -> httpx.Response:
        if b"Provision laptop" in request.content:
            return httpx.Response(422, json={"detail": "Hardware is closed for new tickets."})
        return handler(request)

    monkeypatch.setattr(desk, "handler", laptop_refused)
    desk.answers[("act", "create_ticket")] = {"ticket": {"id": "t-2", "ref": "482"}}
    _hr, _employee, plan, it = await _start(session, tenant)
    by_title = {t.title: t.description or "" for t in it}
    assert "Not sent to CGB Helpdesk" in by_title["Provision laptop"]
    assert "In CGB Helpdesk as ticket #482." in by_title["Create work email"]
    assert plan.status.value == "in_progress"


async def test_a_refusing_helpdesk_never_stops_onboarding(
    session: AsyncSession,
    tenant: Tenant,
    desk: FakeHelpdesk,  # noqa: F811
) -> None:
    await _link(session, tenant)
    desk.answers[("query", "options")] = OPTIONS
    desk.answers[("act", "create_ticket")] = httpx.Response(
        422, json={"detail": "That category is closed for new tickets."}
    )
    _hr, employee, plan, it = await _start(session, tenant)
    assert plan.status.value == "in_progress"
    for task in it:
        assert "Not sent to CGB Helpdesk" in (task.description or "")
        assert "Raise it there by hand." in (task.description or "")
    summaries = (
        await session.scalars(select(AuditLog.summary).where(AuditLog.entity_id == plan.id))
    ).all()
    assert any("could not be sent to CGB Helpdesk" in s for s in summaries)


async def test_hr_sends_a_failed_it_task_again(
    session: AsyncSession,
    tenant: Tenant,
    desk: FakeHelpdesk,  # noqa: F811
) -> None:
    await _link(session, tenant)
    desk.answers[("query", "options")] = OPTIONS
    desk.answers[("act", "create_ticket")] = httpx.Response(
        422, json={"detail": "You don't have a CGB Helpdesk account yet."}
    )
    hr, _employee, _plan, it = await _start(session, tenant)
    laptop = next(t for t in it if t.title == "Provision laptop")
    assert helpdesk_tasks.ticket_state(laptop)["state"] == "failed"

    # The account is sorted out; HR sends it again and it goes, once.
    desk.answers[("act", "create_ticket")] = {"ticket": {"id": "t-9", "ref": "499"}}
    await onboarding.send_task_to_helpdesk(session, hr, laptop.id)
    await session.commit()
    await session.refresh(laptop)
    assert helpdesk_tasks.ticket_state(laptop) == {"state": "sent", "ref": "499", "reason": None}
    assert "Not sent" not in (laptop.description or "")
    with pytest.raises(HTTPException) as again:
        await onboarding.send_task_to_helpdesk(session, hr, laptop.id)
    assert again.value.status_code == 409


async def test_nothing_is_sent_without_the_helpdesk_linked(
    session: AsyncSession,
    tenant: Tenant,
    desk: FakeHelpdesk,  # noqa: F811
) -> None:
    _hr, _employee, _plan, it = await _start(session, tenant)
    assert desk.calls == []
    assert all("Helpdesk" not in (t.description or "") for t in it)


async def test_a_save_that_rolls_back_raises_no_ticket_and_a_plan_is_sent_once(
    session: AsyncSession,
    tenant: Tenant,
    desk: FakeHelpdesk,  # noqa: F811
) -> None:
    await _link(session, tenant)
    desk.answers[("query", "options")] = OPTIONS
    desk.answers[("act", "create_ticket")] = {"ticket": {"id": "t-1", "ref": "481"}}
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Priya Hr")
    joiner = await make_person(session, tenant, role=UserRole.EMPLOYEE, name="Arun Joiner")
    employee = await session.get(Employee, joiner.employee_id)
    employee.date_of_joining = rules.india_today()
    await session.commit()
    template = await onboarding.create_standard_template(session, hr)
    await session.commit()
    asked = PlanCreate(employee_id=employee.id, template_id=template.id)
    tenant_id, hr_id = tenant.id, hr.id

    # The joiner's save fails after the plan was started: nothing reaches the helpdesk.
    await onboarding.start_plan(session, hr, asked)
    await session.rollback()
    await helpdesk_tasks.drain()
    assert [c for c in desk.calls if c["body"]["kind"] == "create_ticket"] == []

    # Saved: one ticket, and committing again sends nothing more.
    await session.refresh(hr)
    plan = await onboarding.start_plan(session, hr, asked)
    await session.commit()
    await helpdesk_tasks.drain()
    await session.commit()
    await helpdesk_tasks.drain()
    assert len([c for c in desk.calls if c["body"]["kind"] == "create_ticket"]) == 1
    await helpdesk_tasks._send_later(tenant_id, hr_id, plan.id)
    assert len([c for c in desk.calls if c["body"]["kind"] == "create_ticket"]) == 1
