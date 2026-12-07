"""The built-in standards the Rule sets page lists are what payroll computes.

Each standard's `rules` is what a version would say to the same effect, so a
month computed with those rules written into the version must come out exactly
as one computed with the standard alone.
"""

from __future__ import annotations

from decimal import Decimal

from app.services.payroll import engine
from app.services.payroll.rule_sets import NATIONAL_RULE_TYPES, rule_problems
from app.services.payroll.standards import STANDARDS
from tests.payroll.conftest import rule_set
from tests.payroll.test_part_month_rules import PF25, cgb_salary, november

BY_CODE = {standard.code: standard for standard in STANDARDS}


def _figures(result) -> list[tuple[str, Decimal]]:
    return [
        (line.code, line.amount)
        for line in result.lines
        if line.code.startswith("PF") or line.code in ("BONUS", "GRATUITY", "BASIC")
    ] + [
        ("pf_employee", result.pf_employee),
        ("pf_employer", result.pf_employer),
        ("pf_employer_charges", result.pf_employer_charges),
    ]


def test_every_standard_is_listed_once_with_its_details() -> None:
    assert len(BY_CODE) == len(STANDARDS)
    assert set(BY_CODE) == {"pay_pro_rating", "pf_employer_charges", "pf_ceiling_part_month"}
    for standard in STANDARDS:
        assert standard.rule_type in NATIONAL_RULE_TYPES
        assert standard.added_on >= standard.effective_from
        for text in (standard.title, standard.summary, standard.before, standard.after):
            assert text.strip()
        assert all(key in standard.rules for key in standard.keys)


def test_the_listed_values_are_the_ones_payroll_uses() -> None:
    pro_rating = BY_CODE["pay_pro_rating"]
    assert pro_rating.rules == {
        "pro_rate_codes": list(engine.STANDARD_PRORATION_CODES),
        "rounding": engine.STANDARD_PRORATION_ROUNDING,
    }
    assert pro_rating.effective_from == engine.STANDARD_PRORATION_FROM
    charges = BY_CODE["pf_employer_charges"]
    assert charges.rules == {engine.PF_CHARGES_KEY: 1}
    assert Decimal(charges.rules[engine.PF_CHARGES_KEY]) == engine.STANDARD_PF_CHARGES_RATE
    assert charges.effective_from == engine.STANDARD_PF_CHARGES_FROM
    assert BY_CODE["pf_ceiling_part_month"].rules == {"prorate_wage_ceiling": True}


def test_each_standards_rules_are_a_valid_version() -> None:
    assert rule_problems("proration", BY_CODE["pay_pro_rating"].rules) == []
    pf = dict(PF25)
    for code in ("pf_employer_charges", "pf_ceiling_part_month"):
        pf.update(BY_CODE[code].rules)
    assert rule_problems("pf", pf) == []


def test_writing_the_pf_standards_into_the_version_changes_nothing() -> None:
    written = dict(PF25)
    for code in ("pf_employer_charges", "pf_ceiling_part_month"):
        written.update(BY_CODE[code].rules)
    salary = cgb_salary("25833", "10334", "11007", "1735")
    for paid in (30, 20, 6):
        assert _figures(november(salary, paid=paid)) == _figures(
            november(salary, paid=paid, pf=written)
        )
    # The 20 of 30 days the page's example names.
    result = november(salary, paid=20)
    assert (result.pf_employee, result.pf_employer) == (Decimal("2000.00"), Decimal("2167.00"))


def test_writing_the_pay_pro_rating_standard_into_a_version_changes_nothing() -> None:
    standard = BY_CODE["pay_pro_rating"]
    salary = cgb_salary("20834", "8334", "6375", "1735")
    written = {"proration": rule_set("proration", standard.rules)}
    assert _figures(november(salary, paid=23)) == _figures(november(salary, paid=23, rules=written))
    # The page's example: Bonus 1,735 for 23 of 30 days pays 1,330.
    bonus = next(line.amount for line in november(salary, paid=23).lines if line.code == "BONUS")
    assert bonus == Decimal("1330.00")
