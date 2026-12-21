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
