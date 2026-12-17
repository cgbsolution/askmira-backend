"""Each IT task's helpdesk ticket goes in the category its title points to.

No database: `_pick_category` only reads the task's title and instructions and
the helpdesk's categories.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.onboarding.helpdesk_tasks import _pick_category

CGB_LIKE = {"Software": ["Email", "VPN"], "Hardware": ["Laptop Issue", "New Laptop"]}
OTHER = {
    "IT Access": ["New account", "Password reset"],
    "Hardware & Assets": ["Repair", "New laptop"],
    "General": [],
}


def _task(title: str, description: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(title=title, description=description)


@pytest.mark.parametrize(
    ("categories", "title", "expected"),
    [
        (CGB_LIKE, "Provision laptop", ("Hardware", "New Laptop")),
        (CGB_LIKE, "Create work email", ("Software", "Email")),
        (CGB_LIKE, "VPN access", ("Software", "VPN")),
        # The old combined task still files as hardware.
        (CGB_LIKE, "Provision laptop and work email", ("Hardware", "New Laptop")),
        (OTHER, "Provision laptop", ("Hardware & Assets", "New laptop")),
        (OTHER, "Create work email", ("IT Access", "New account")),
    ],
)
def test_a_task_files_where_its_title_points(categories, title, expected) -> None:
    assert _pick_category(categories, _task(title)) == expected


def test_a_fault_sub_category_loses_to_a_setup_one() -> None:
    hardware = {"Hardware": ["Laptop Issue", "Laptop Repair", "Laptop"]}
    assert _pick_category(hardware, _task("Provision laptop")) == ("Hardware", "Laptop")


def test_the_instructions_count_when_the_title_says_nothing() -> None:
    task = _task("Day-one setup", "Mailbox and Slack account ready before they arrive.")
    assert _pick_category(CGB_LIKE, task) == ("Software", "Email")


def test_without_a_fit_it_falls_back_to_onboarding_then_the_first_category() -> None:
    assert _pick_category({"Joiner setup": ["New joiner"], "Other": []}, _task("Welcome kit")) == (
        "Joiner setup",
        "New joiner",
    )
    assert _pick_category({"General": ["Other"]}, _task("Welcome kit")) == ("General", "")
    assert _pick_category({}, _task("Provision laptop")) is None
