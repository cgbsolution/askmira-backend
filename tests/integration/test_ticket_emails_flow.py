"""A conversation by email from a CGB Helpdesk ticket, end to end.

IT writes to HR and HR writes back, as often as they like, each with the sender
on copy and the message on the ticket; a colleague is refused; only a message
sent as the task finishes it, and only once.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import OnboardingTaskStatus, ProductLink, Tenant, TicketEmail, UserRole
from app.services.onboarding import helpdesk_tasks
from app.services.products import ticket_emails as tc
from tests.integration.conftest import requires_db
from tests.integration.platform_support import make_person
from tests.integration.test_helpdesk_link import TICKET, FakeHelpdesk, _link, desk  # noqa: F401
from tests.integration.test_onboarding_helpdesk_tasks import OPTIONS, _Same, _start

pytestmark = requires_db

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


async def test_hr_and_it_write_to_each_other_from_the_ticket(
    session: AsyncSession,
    tenant: Tenant,
    desk: FakeHelpdesk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(settings, "FILE_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(helpdesk_tasks, "session_factory", _Same(session))
    await _link(session, tenant)
    desk.answers[("query", "options")] = OPTIONS
    # One ticket number for both tasks here, so point one task elsewhere below.
    desk.answers[("act", "create_ticket")] = {"ticket": {"id": TICKET, "ref": "3F2B1C4D"}}
    hr, _employee, _plan, it_tasks = await _start(session, tenant)
    task, other = it_tasks
    other.description = other.description.replace("3F2B1C4D", "AAAA1111")
    it = await make_person(session, tenant, role=UserRole.EMPLOYEE, name="Sanjeev Kumar")
    colleague = await make_person(session, tenant, role=UserRole.EMPLOYEE, name="Someone Else")
    link = await session.scalar(select(ProductLink).where(ProductLink.tenant_id == tenant.id))
    link.member_roles = {it.email.lower(): "it"}
    await session.commit()

    desk.answers[("query", "ticket")] = {
        "ticket": {"id": TICKET, "ref": "3F2B1C4D", "assignee": "Sanjeev Kumar"}
    }
    desk.answers[("act", "reply")] = {"message": {"id": "m-1"}}

    seen = await tc.read(session, it, TICKET)
    assert seen["can_send"] and seen["can_finish"] and seen["to"] == hr.full_name
    seen = await tc.read(session, colleague, TICKET)
    assert not seen["can_send"] and not seen["can_finish"]
    with pytest.raises(HTTPException) as refused:
        await tc.send(session, colleague, TICKET, message="x", cc=[], files=[])
    assert refused.value.status_code == 403

    page = await tc.send(
        session, it, TICKET, message="All set", cc=["x@acme.in"], files=[("setup.exe", PDF)]
    )
    (first,) = page["emails"]
    assert first["to"] == hr.full_name and first["cc"] == [it.email.lower(), "x@acme.in"]
    assert first["files"][0]["name"] == "setup.pdf"
    assert first["emailed"] is False and first["email_error"] == tc.NO_RELAY
    assert first["helpdesk_message_id"] == "m-1"
    assert "All set" in desk.calls[-1]["body"]["params"]["message"]
    await session.refresh(task)
    assert task.status is OnboardingTaskStatus.PENDING, "a plain message never finishes the task"

    page = await tc.send(session, hr, TICKET, message="Thanks", cc=[], files=[])
    assert [e["to"] for e in page["emails"]] == [hr.full_name, it.full_name]
    assert len((await session.scalars(select(TicketEmail))).all()) == 2

    name, mime, data = await tc.download(session, it, TICKET, first["id"], 0)
    assert (name, mime) == ("setup.pdf", "application/pdf") and data.startswith(b"%PDF")

    page = await tc.send(session, it, TICKET, message="Done", cc=[], files=[], finish=True)
    assert len(page["emails"]) == 3
    assert page["done"]["by"] == it.full_name and page["can_finish"] is False
    assert page["can_send"] is True, "people can still write once it is done"
    with pytest.raises(HTTPException) as twice:
        await tc.send(session, it, TICKET, message="Again", cc=[], files=[], finish=True)
    assert twice.value.status_code == 409
