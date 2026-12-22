"""Writing by email from a helpdesk ticket: who may, to whom, and what the email holds.

No database: the rules and the email step on their own. The whole flow is in
tests/integration/test_ticket_emails_flow.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import ClassVar

import pytest

from app.models.exit_workflow import ClearanceOwnerRole, ClearanceStatus, ExitStatus
from app.models.onboarding import (
    OnboardingOwnerType,
    OnboardingPlanStatus,
    OnboardingTaskStatus,
    OnboardingTaskType,
)
from app.models.user import UserRole
from app.services.notifications.adapters import OutboundMessage, PermanentFailure, SmtpEmailAdapter
from app.services.products import ticket_emails as tc


def person(role: UserRole = UserRole.EMPLOYEE, **extra):
    return SimpleNamespace(
        id=uuid.uuid4(),
        role=role,
        employee_id=uuid.uuid4(),
        full_name="Sanjeev K",
        email=f"{uuid.uuid4().hex[:6]}@a.in",
        **extra,
    )


def context(**task):
    fields = {
        "id": uuid.uuid4(),
        "title": "Create work email",
        "owner_type": OnboardingOwnerType.IT,
        "assignee_user_id": None,
        "status": OnboardingTaskStatus.PENDING,
        "task_type": OnboardingTaskType.GENERAL,
        **task,
    }
    plan = SimpleNamespace(status=OnboardingPlanStatus.IN_PROGRESS, employee_id=uuid.uuid4())
    return tc._Context(ticket={}, ticket_id=uuid.uuid4(), task=SimpleNamespace(**fields), plan=plan)


def exit_context(**item):
    """A ticket the exit checklist raised for a leaver's IT item."""
    fields = {
        "id": uuid.uuid4(),
        "description": "Laptop and charger\n\nIn CGB Helpdesk as ticket #EC52CE29.",
        "owner_role": ClearanceOwnerRole.HR.value,
        "owner_user_id": None,
        "status": ClearanceStatus.PENDING,
        "cleared_at": None,
        "cleared_by_user_id": None,
        **item,
    }
    record = SimpleNamespace(
        status=ExitStatus.NOTICE_PERIOD, employee_id=uuid.uuid4(), accepted_by_user_id=None
    )
    return tc._Context(
        ticket={}, ticket_id=uuid.uuid4(), item=SimpleNamespace(**fields), exit=record
    )


def people(assigner=None, holder=None, doer=None) -> tc._People:
    return tc._People(assigner=assigner, holder=holder, doer=doer)


def test_the_assignee_the_tickets_holder_and_hr_may_finish_and_nobody_else() -> None:
    it, hr, other = person(), person(UserRole.ADMIN), person()
    found = context()
    assert tc._may_finish(it, found, people(holder=it))
    assert tc._may_finish(hr, found, people())
    assert not tc._may_finish(other, found, people(holder=it))
    assert tc._may_finish(other, context(assignee_user_id=other.id), people())
    assert not tc._may_finish(hr, context(status=OnboardingTaskStatus.DONE), people())


@pytest.mark.parametrize("role", [UserRole.EMPLOYEE, UserRole.ADMIN])
def test_the_new_joiner_neither_finishes_nor_writes(role: UserRole) -> None:
    joiner, found = person(role), context()
    found.plan.employee_id = joiner.employee_id
    assert not tc._may_finish(joiner, found, people(holder=joiner))
    assert not tc._may_send(joiner, found, people(holder=joiner))
    # Unless they are the one who gave the task.
    assert tc._may_send(joiner, found, people(assigner=joiner))


def test_only_people_in_the_conversation_may_write() -> None:
    other, found = person(), context()
    assert not tc._may_send(other, found, people())
    found.rows = [SimpleNamespace(to_email="hr@a.in", cc_emails=[other.email])]
    assert tc._may_send(other, found, people())
    found.ticket["can_reply"] = False
    assert not tc._may_send(other, found, people())
    assert not tc._may_send(other, tc._Context(ticket={}, ticket_id=uuid.uuid4()), people())


def test_a_message_goes_to_the_other_side() -> None:
    hr, it = person(UserRole.ADMIN), person()
    both = people(assigner=hr, doer=("Sanjeev K", it.email))
    assert tc._other_side(it, both) == (hr.full_name, hr.email)
    assert tc._other_side(hr, both) == ("Sanjeev K", it.email)
    assert tc._other_side(hr, people(assigner=hr)) is None, "unknown: the sender says who"


def test_copies_are_unique_and_never_repeat_the_recipient() -> None:
    assert tc._copies("hr@a.in", "IT@a.in", None, "hr@A.in", "it@a.in", "x@a.in") == [
        "it@a.in",
        "x@a.in",
    ]


class _Smtp:
    sent: ClassVar[list] = []

    def __init__(self, *_: object, **__: object) -> None: ...
    def __enter__(self):
        return self

    def __exit__(self, *_: object) -> None: ...
    def starttls(self, **_: object) -> None: ...
    def send_message(self, message):
        _Smtp.sent.append(message)
        return {}


async def test_the_email_names_its_copies_and_drops_a_crafted_one() -> None:
    _Smtp.sent = []
    adapter = SmtpEmailAdapter(host="h", port=1, from_address="a@a.in", smtp_factory=_Smtp)
    await adapter.send(
        OutboundMessage(
            recipient_name="HR",
            recipient_email="hr@a.in",
            recipient_phone=None,
            subject="Done",
            body="x",
            event_key="e",
            thread="ticketabc",
            cc=("it@a.in", "bad@a.in\r\nBcc: evil@x.in", "hr@a.in"),
        )
    )
    assert _Smtp.sent[0]["To"] == "hr@a.in"
    assert _Smtp.sent[0]["Cc"] == "it@a.in"
    assert _Smtp.sent[0]["References"] == "<ticketabc@a.in>"


@pytest.fixture
def emailing(monkeypatch: pytest.MonkeyPatch):
    """The email step with a stand-in mail server; returns (run, sent)."""
    sent: list[OutboundMessage] = []

    async def run(relay: str = "tenant_smtp", fails: Exception | None = None):
        class Adapter:
            async def send(self, message: OutboundMessage) -> None:
                if fails:
                    raise fails
                sent.append(message)

        async def adapter_for(*_: object):
            return Adapter(), relay

        async def compose(*_: object, **kwargs: object):
            return SimpleNamespace(text=kwargs["body"], html="<p></p>", images=())

        async def get(_model: object, _id: object):
            return SimpleNamespace(full_name="Arun Joiner", employee_code="E1")

        monkeypatch.setattr(tc.dispatch, "email_adapter_for", adapter_for)
        monkeypatch.setattr(tc.email_brand, "compose", compose)

        async def names(*_: object):
            return {writer: "Sanjeev K"}

        monkeypatch.setattr(tc, "_names", names)
        writer = uuid.uuid4()
        found = context()
        found.messages = [
            {"id": "m1", "from": "Priya", "text": "Please set it up", "at": "2026-12-21T06:00:00Z"},
            {"id": "m9", "from": "Priya", "text": "Written later", "at": "2026-12-22T06:00:00Z"},
            {"id": "m2", "from": "IT", "text": "Already an email", "at": "2026-12-21T06:30:00Z"},
        ]

        def row(at: datetime, message: str, **extra: object):
            return SimpleNamespace(
                id=uuid.uuid4(),
                tenant_id=uuid.uuid4(),
                sent_by_user_id=writer,
                created_at=at,
                message=message,
                files=[
                    {"key": "k", "name": "setup.pdf", "size": 3, "mime_type": "application/pdf"}
                ],
                to_name="Priya",
                to_email="hr@a.in",
                cc_emails=["it@a.in"],
                emailed_at=None,
                email_error=None,
                **extra,
            )

        day = datetime(2026, 12, 21, tzinfo=UTC)
        first = row(day.replace(hour=6, minute=30), "On it", helpdesk_message_id="m2")
        now = row(day.replace(hour=7), "Email and Teams are ready", helpdesk_message_id=None)
        found.rows = [first]
        await tc._email(SimpleNamespace(get=get), person(), found, now, [b"pdf"])
        return now

    return run, sent


async def test_the_other_side_gets_the_message_files_and_what_came_before(emailing) -> None:
    run, sent = emailing
    row = await run()
    assert row.emailed_at is not None and row.email_error is None
    (message,) = sent
    assert (message.recipient_email, message.cc) == ("hr@a.in", ("it@a.in",))
    assert message.subject == "Create work email: Arun Joiner (E1)"
    assert [(a.filename, a.data) for a in message.attachments] == [("setup.pdf", b"pdf")]
    body = message.body
    order = [
        body.index(t) for t in ("Email and Teams are ready", "Earlier", "On it", "Please set it up")
    ]
    assert order == sorted(order), "newest first below the new message"
    assert "21 Dec 2026, 11:30 AM" in body, "times as people in India read them"
    assert "Already an email" not in body, "a message kept in both places is quoted once"
    assert "Written later" not in body


async def test_an_email_that_did_not_go_is_never_called_sent(emailing) -> None:
    run, sent = emailing
    row = await run(relay="console")
    assert row.emailed_at is None and row.email_error == tc.NO_RELAY
    row = await run(fails=PermanentFailure("refused"))
    assert row.emailed_at is None and row.email_error == "refused"
    row = await run(fails=RuntimeError("boom"))
    assert row.emailed_at is None and "boom" not in row.email_error
    assert sent == []


# ── A leaver's IT item from the exit checklist ─────────────────────────────


def test_an_exit_items_ticket_is_work_to_write_about() -> None:
    found = exit_context()
    assert found.has_work and found.title == "Laptop and charger"
    assert found.employee_id == found.exit.employee_id
    assert found.is_open and found.done is None


def test_on_an_exit_item_the_starter_hr_the_owner_and_the_holder_write() -> None:
    starter, hr, it, owner, other = (
        person(),
        person(UserRole.ADMIN),
        person(),
        person(),
        person(),
    )
    found = exit_context(owner_role=ClearanceOwnerRole.NAMED_USER.value, owner_user_id=owner.id)
    assert tc._may_send(starter, found, people(assigner=starter))
    assert tc._may_send(hr, found, people())
    assert tc._may_send(it, found, people(holder=it))
    assert tc._may_send(owner, found, people())
    assert not tc._may_send(other, found, people(holder=it))


@pytest.mark.parametrize("role", [UserRole.EMPLOYEE, UserRole.ADMIN])
def test_the_leaver_neither_signs_off_nor_writes(role: UserRole) -> None:
    leaver, found = person(role), exit_context()
    found.exit.employee_id = leaver.employee_id
    assert not tc._may_finish(leaver, found, people(holder=leaver))
    assert not tc._may_send(leaver, found, people(holder=leaver))


def test_hr_the_owner_and_the_holder_sign_an_exit_item_off_while_it_is_open() -> None:
    hr, it, owner, other = person(UserRole.ADMIN), person(), person(), person()
    found = exit_context(owner_role=ClearanceOwnerRole.NAMED_USER.value, owner_user_id=owner.id)
    assert tc._may_finish(hr, found, people())
    assert tc._may_finish(it, found, people(holder=it))
    assert tc._may_finish(owner, found, people())
    assert not tc._may_finish(other, found, people(holder=it))
    # A reporting-manager owner is not a named user: no write access by that alone.
    manager_item = exit_context(
        owner_role=ClearanceOwnerRole.REPORTING_MANAGER.value, owner_user_id=other.id
    )
    assert not tc._may_finish(other, manager_item, people())
    signed = exit_context(status=ClearanceStatus.CLEARED, cleared_at=datetime.now(UTC))
    assert not tc._may_finish(hr, signed, people())
    assert signed.done is not None
    cancelled = exit_context()
    cancelled.exit.status = ExitStatus.CANCELLED
    assert not tc._may_finish(hr, cancelled, people())


async def test_the_email_about_an_exit_item_names_the_leaver(monkeypatch) -> None:
    sent: list[OutboundMessage] = []

    class Adapter:
        async def send(self, message: OutboundMessage) -> None:
            sent.append(message)

    async def adapter_for(*_: object):
        return Adapter(), "tenant_smtp"

    async def compose(*_: object, **kwargs: object):
        return SimpleNamespace(text=kwargs["body"], html="<p></p>", images=())

    async def names(*_: object):
        return {}

    async def get(_model: object, _id: object):
        return SimpleNamespace(full_name="Gopal Pandey", employee_code="CDL26-789")

    monkeypatch.setattr(tc.dispatch, "email_adapter_for", adapter_for)
    monkeypatch.setattr(tc.email_brand, "compose", compose)
    monkeypatch.setattr(tc, "_names", names)
    row = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        sent_by_user_id=None,
        created_at=datetime(2026, 12, 22, 11, tzinfo=UTC),
        message="Please hand the laptop in on Friday",
        files=[],
        to_name="Sanjeev Kumar",
        to_email="it@a.in",
        cc_emails=["hr@a.in"],
        emailed_at=None,
        email_error=None,
    )
    await tc._email(SimpleNamespace(get=get), person(), exit_context(), row, [])
    (message,) = sent
    assert message.subject == "Laptop and charger: Gopal Pandey (CDL26-789)"
    assert message.cc == ("hr@a.in",)
    assert row.emailed_at is not None
