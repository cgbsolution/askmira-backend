"""The workspace's payroll choices read safely from whatever the tenant holds.

Paying Expense Genie claims with salary is how payroll behaved before the
switch existed, so anything but an explicit ``false`` reads as on.
"""

from __future__ import annotations

import types

import pytest

from app.services.payroll.payroll_settings import _read


@pytest.mark.parametrize(
    ("settings", "pays"),
    [
        (None, True),
        ({}, True),
        ({"payroll": None}, True),
        ({"payroll": "junk"}, True),
        ({"payroll": {}}, True),
        ({"payroll": {"pay_expense_genie_claims": True}}, True),
        ({"payroll": {"pay_expense_genie_claims": None}}, True),
        ({"payroll": {"pay_expense_genie_claims": False}}, False),
        ({"payroll": {"pay_expense_genie_claims": False, "other": 1}, "ai": {}}, False),
    ],
)
def test_only_an_explicit_false_switches_claims_off(settings, pays) -> None:
    assert _read(types.SimpleNamespace(settings=settings)).pay_expense_genie_claims is pays


def test_no_workspace_reads_as_the_default() -> None:
    assert _read(None).pay_expense_genie_claims is True
