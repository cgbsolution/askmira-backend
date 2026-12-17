"""HR unticks checklist tasks that do not apply to one joiner.

No database: `_left_out` only checks the ids against the checklist's tasks.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.schemas.onboarding import JoinerCreate, PlanCreate
from app.services.onboarding.service import _left_out

TEMPLATE = SimpleNamespace(name="Standard onboarding (India)")


def _task(title: str, mandatory: bool = True) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), title=title, is_mandatory=mandatory)


LAPTOP = _task("Provision laptop")
EMAIL = _task("Create work email")
PREVIOUS = _task("Upload previous employment documents", mandatory=False)
TASKS = [LAPTOP, EMAIL, PREVIOUS]


def test_nothing_unticked_leaves_nothing_out() -> None:
    assert _left_out(TEMPLATE, TASKS, []) == []


def test_any_task_may_be_left_out_mandatory_included() -> None:
    # A rehire who has a laptop: the IT task (mandatory) is unticked, so no ticket for it.
    assert _left_out(TEMPLATE, TASKS, [LAPTOP.id, PREVIOUS.id]) == [LAPTOP, PREVIOUS]


def test_the_same_task_twice_counts_once() -> None:
    assert _left_out(TEMPLATE, TASKS, [PREVIOUS.id, PREVIOUS.id]) == [PREVIOUS]


def test_a_task_from_another_checklist_is_refused() -> None:
    with pytest.raises(HTTPException) as refused:
        _left_out(TEMPLATE, TASKS, [uuid.uuid4()])
    assert refused.value.status_code == 422
    assert "not on the checklist" in refused.value.detail


def test_at_least_one_task_stays() -> None:
    with pytest.raises(HTTPException) as refused:
        _left_out(TEMPLATE, TASKS, [t.id for t in TASKS])
    assert refused.value.status_code == 422


def test_leaving_tasks_out_needs_a_checklist() -> None:
    employee = {
        "employee_code": "NJ1",
        "first_name": "Ravi",
        "work_email": "ravi@example.com",
        "date_of_joining": "2027-01-01",
    }
    with pytest.raises(ValueError, match="Choose a checklist"):
        JoinerCreate(employee=employee, skip_task_ids=[LAPTOP.id])
    assert PlanCreate(employee_id=uuid.uuid4(), template_id=uuid.uuid4()).skip_task_ids == []
