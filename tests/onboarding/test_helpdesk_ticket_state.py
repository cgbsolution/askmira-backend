"""Where an IT task stands with CGB Helpdesk, read from the note sending left on it.

No database: `ticket_state` and `_drop_failures` only read and edit the task's text.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.models import OnboardingOwnerType
from app.services.onboarding.helpdesk_tasks import _drop_failures, ticket_state

INSTRUCTIONS = "Laptop imaged, set up and ready to hand over on day one."
FAILED = (
    "Not sent to CGB Helpdesk (CGB Helpdesk could not do that: works for another "
    "company (Artbox)). Raise it there by hand."
)


def _task(description: str | None, owner=OnboardingOwnerType.IT) -> SimpleNamespace:
    return SimpleNamespace(owner_type=owner, description=description)


def test_a_sent_task_carries_its_ticket_number() -> None:
    task = _task(f"{INSTRUCTIONS}\n\nIn CGB Helpdesk as ticket #482.")
    assert ticket_state(task) == {"state": "sent", "ref": "482", "reason": None}


def test_sent_without_a_number() -> None:
    assert ticket_state(_task("Sent to CGB Helpdesk."))["state"] == "sent"


def test_a_failed_task_carries_the_helpdesks_reason_brackets_and_all() -> None:
    state = ticket_state(_task(f"{INSTRUCTIONS}\n\n{FAILED}"))
    assert state["state"] == "failed"
    assert state["reason"] == ("CGB Helpdesk could not do that: works for another company (Artbox)")


def test_never_sent_or_not_an_it_task_has_no_state() -> None:
    assert ticket_state(_task(INSTRUCTIONS))["state"] is None
    assert ticket_state(_task(None))["state"] is None
    hr_task = _task("In CGB Helpdesk as ticket #1.", owner=OnboardingOwnerType.HR)
    assert ticket_state(hr_task)["state"] is None


def test_the_last_note_wins() -> None:
    task = _task(f"{INSTRUCTIONS}\n\n{FAILED}\n\nIn CGB Helpdesk as ticket #490.")
    assert ticket_state(task) == {"state": "sent", "ref": "490", "reason": None}


def test_sending_again_drops_the_old_failure_and_keeps_the_instructions() -> None:
    task = _task(f"{INSTRUCTIONS}\n\n{FAILED}")
    _drop_failures(task)
    assert task.description == INSTRUCTIONS
    lone = _task(FAILED)
    _drop_failures(lone)
    assert lone.description is None
