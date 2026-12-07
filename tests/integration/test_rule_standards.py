"""Rule sets lists AskMiraa's built-in standards beside the workspace's versions.

Every rule payroll applies is on the page: a standard is "in force" until the
workspace's own version in force replaces it, and only its own versions count.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll import PayrollRuleSet
from app.models.user import User
from app.services.payroll import rule_sets
from tests.integration.conftest import requires_db

pytestmark = requires_db

PF = {
    "wage_ceiling": 25000,
    "employee_rate": 12,
    "employer_rate": 12,
    "eps_wage_ceiling": 25000,
    "edli_wage_ceiling": 25000,
    "eps_rate": 8.33,
    "apply_wage_ceiling": True,
    "contribution_rounding": "nearest_rupee",
}


async def _version(
    session: AsyncSession,
    user: User,
    rule_type: str,
    rules: dict,
    start: date,
    *,
    end: date | None = None,
    version: int = 1,
    approved: bool = True,
) -> PayrollRuleSet:
    row = PayrollRuleSet(
        tenant_id=user.tenant_id,
        rule_type=rule_type,
        jurisdiction="IN",
        version=version,
        effective_from=start,
        effective_to=end,
        rules=rules,
        source_reference="test",
        created_by_user_id=user.id,
        approved_by_user_id=user.id if approved else None,
        approved_at=datetime.now(UTC) if approved else None,
    )
    session.add(row)
    await session.commit()
    return row


async def _status(session: AsyncSession, user: User) -> dict[str, tuple]:
    return {
        s.code: (s.status, s.replaced_by_version, s.replaced_by_approved)
        for s in await rule_sets.list_standards(session, user)
    }


async def test_every_standard_is_listed_with_what_it_does(session, hr_user) -> None:
    standards = await rule_sets.list_standards(session, hr_user)
    assert [s.code for s in standards] == [
        "pay_pro_rating",
        "pf_employer_charges",
        "pf_ceiling_part_month",
    ]
    charges = standards[1]
    assert charges.rule_type == "pf"
    assert charges.effective_from == date(2026, 11, 1)
    assert charges.added_on == date(2026, 12, 7)
    assert charges.rules == {"employer_charges_rate": 1}
    assert "3,250" in charges.after and charges.change
    assert all(s.status == "in_force" for s in standards)


async def test_versions_without_the_keys_leave_the_pf_standards_in_force(session, hr_user) -> None:
    # As on CGB and Artbox: version 2 from 17 Sep 2026 sets neither key.
    await _version(
        session,
        hr_user,
        "pf",
        {**PF, "wage_ceiling": 15000},
        date(2014, 9, 1),
        end=date(2026, 9, 16),
    )
    await _version(session, hr_user, "pf", PF, date(2026, 9, 17), version=2)
    status = await _status(session, hr_user)
    assert status["pf_employer_charges"] == ("in_force", None, None)
    assert status["pf_ceiling_part_month"] == ("in_force", None, None)
    assert status["pay_pro_rating"] == ("in_force", None, None)


async def test_a_version_setting_a_key_replaces_only_that_standard(session, hr_user) -> None:
    await _version(session, hr_user, "pf", PF, date(2026, 9, 17), end=date(2026, 10, 31))
    await _version(
        session,
        hr_user,
        "pf",
        {**PF, "employer_charges_rate": 0},
        date(2026, 11, 1),
        version=2,
        approved=False,
    )
    status = await _status(session, hr_user)
    assert status["pf_employer_charges"] == ("replaced", 2, False)
    assert status["pf_ceiling_part_month"] == ("in_force", None, None)


async def test_a_version_ended_before_the_standard_does_not_replace_it(session, hr_user) -> None:
    await _version(
        session,
        hr_user,
        "pf",
        {**PF, "prorate_wage_ceiling": False},
        date(2026, 9, 17),
        end=date(2026, 10, 31),
    )
    await _version(session, hr_user, "pf", PF, date(2026, 11, 1), version=2)
    assert (await _status(session, hr_user))["pf_ceiling_part_month"][0] == "in_force"


async def test_any_pay_pro_rating_version_replaces_that_standard(session, hr_user) -> None:
    await _version(
        session,
        hr_user,
        "proration",
        {"pro_rate_codes": ["BONUS"], "rounding": "paise"},
        date(2026, 12, 1),
    )
    assert (await _status(session, hr_user))["pay_pro_rating"] == ("replaced", 1, True)


async def test_another_workspaces_versions_never_count(session, hr_user, other_hr_user) -> None:
    await _version(
        session,
        other_hr_user,
        "pf",
        {**PF, "employer_charges_rate": 0, "prorate_wage_ceiling": False},
        date(2026, 11, 1),
    )
    await _version(
        session,
        other_hr_user,
        "proration",
        {"pro_rate_codes": [], "rounding": "paise"},
        date(2026, 11, 1),
    )
    assert all(s[0] == "in_force" for s in (await _status(session, hr_user)).values())
    assert all(s[0] == "replaced" for s in (await _status(session, other_hr_user)).values())
