"""Employer PF at 13%: the 12% contribution plus 1% admin and EDLI charges.

CGB's salary sheets and CTC calculator put employer PF at 13% of PF wages up to
the ₹25,000 ceiling, so ₹3,250 at most; the employee pays 12%, ₹3,000 at most.
Payroll does the same from 1 Nov 2026 with no rule set entry. The charges stay
inside the payslip's employer PF and are kept apart, because the PF return
(ECR) files the 12% contribution alone.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.models.payroll import Payslip
from app.services.filings.service import _pf_contribution
from app.services.filings.wages import compute_ecr_wages
from app.services.payroll.engine import (
    STANDARD_PF_CHARGES_FROM,
    PayrollInput,
    PayrollRuleError,
    compute_payroll,
    pf_charges_rate,
)
from app.services.payroll.rule_sets import rule_problems
from tests.payroll.conftest import rule_set
from tests.payroll.test_engine_statutory_manual import _with_manual
from tests.payroll.test_pf25_and_esi_on_pf_wages import PF25, cgb_salary

NOVEMBER = (date(2026, 11, 1), date(2026, 11, 30))
OCTOBER = (date(2026, 10, 1), date(2026, 10, 31))


def month(salary, rules: dict | None = None, period=NOVEMBER, **kwargs):
    start, end = period
    return compute_payroll(
        PayrollInput(
            employee_salary=salary,
            period_start=start,
            period_end=end,
            working_days=Decimal((end - start).days + 1),
            rule_sets={"pf": rule_set("pf", rules or PF25)},
            **kwargs,
        )
    )


def above_ceiling():
    return cgb_salary("45256", "18103", "21727", "0")


def below_ceiling():
    return cgb_salary("16335", "6534", "4999", "1361")


def line(result, code: str):
    return next(line for line in result.lines if line.code == code)


def test_above_the_ceiling_employer_pf_is_3250_and_the_employee_pays_3000() -> None:
    result = month(above_ceiling())
    assert result.pf_employee == Decimal("3000.00")
    assert result.pf_employer == Decimal("3250.00")
    assert result.pf_employer_charges == Decimal("250.00")
    basis = line(result, "PF_EMPLOYER").basis
    assert basis.startswith("13% of PF wages 25000")
    assert "12% PF + 1% admin/EDLI" in basis


def test_the_company_pays_the_charges_and_take_home_does_not_move() -> None:
    with_charges = month(above_ceiling())
    without = month(above_ceiling(), {**PF25, "employer_charges_rate": 0})
    assert without.pf_employer == Decimal("3000.00")
    assert without.pf_employer_charges == Decimal("0")
    assert with_charges.net_pay == without.net_pay
    assert with_charges.employer_cost - without.employer_cost == Decimal("250.00")


def test_below_the_ceiling_it_is_13_percent_of_the_whole_basic_rounded_up() -> None:
    # 13% of 16,335 is 2,123.55: 2,124, as the CTC calculator's ROUNDUP has it.
    result = month(below_ceiling())
    assert result.pf_employee == Decimal("1960.00")
    assert result.pf_employer == Decimal("2124.00")
    assert result.pf_employer_charges == Decimal("164.00")


def test_months_before_the_standard_compute_as_they_were_paid() -> None:
    result = month(above_ceiling(), period=OCTOBER)
    assert result.pf_employer == Decimal("3000.00")
    assert result.pf_employer_charges == Decimal("0")
    assert line(result, "PF_EMPLOYER").basis.startswith("12% of PF wages")


def test_a_pf_version_of_its_own_sets_the_charges_whatever_the_date() -> None:
    result = month(above_ceiling(), {**PF25, "employer_charges_rate": "0.5"}, period=OCTOBER)
    assert result.pf_employer == Decimal("3125.00")
    assert result.pf_employer_charges == Decimal("125.00")


def test_no_charges_where_the_employer_contributes_nothing() -> None:
    result = month(above_ceiling(), {**PF25, "employer_rate": 0})
    assert result.pf_employer == Decimal("0")
    assert result.pf_employer_charges == Decimal("0")


def test_paise_rules_keep_paise() -> None:
    result = month(below_ceiling(), {**PF25, "contribution_rounding": "paise"})
    assert result.pf_employer == Decimal("2123.55")
    assert result.pf_employer_charges == Decimal("163.35")


def test_a_typed_employer_pf_is_the_whole_figure_split_12_to_1() -> None:
    result = month(_with_manual(above_ceiling(), "PF_ER_MANUAL", "3250"))
    assert result.pf_employer == Decimal("3250")
    assert result.pf_employer_charges == Decimal("250.00")
    assert "250.00 admin/EDLI" in line(result, "PF_EMPLOYER").basis


def test_a_typed_zero_employer_pf_has_no_charges() -> None:
    result = month(_with_manual(above_ceiling(), "PF_ER_MANUAL", "0"))
    assert result.pf_employer == Decimal("0")
    assert result.pf_employer_charges == Decimal("0")


def test_a_part_month_charges_on_the_pro_rated_ceiling_wages() -> None:
    # 15 of 30 days of Basic 45,256 is 22,628, above the month's 12,500 share of
    # the 25,000 ceiling: 12% is 1,500 and 13% 1,625.
    result = month(above_ceiling(), not_employed_days=Decimal(15))
    assert result.pf_employee == Decimal("1500.00")
    assert result.pf_employer == Decimal("1625.00")
    assert result.pf_employer_charges == Decimal("125.00")


def test_the_pf_return_files_the_contribution_without_the_charges() -> None:
    result = month(above_ceiling())
    payslip = Payslip(
        pf_employer=result.pf_employer, pf_employer_charges=result.pf_employer_charges
    )
    contribution = _pf_contribution(payslip)
    assert contribution == Decimal("3000.00")
    wages = compute_ecr_wages(
        rules={**PF25, "eps_wage_ceiling": 15000, "edli_wage_ceiling": 15000},
        gross_earnings=result.gross_earnings,
        pf_wage_base=result.pf_wage_base,
        pf_employee=result.pf_employee,
        pf_employer=contribution,
        lop_days=Decimal(0),
    )
    assert wages.employee_share == Decimal("3000.00")
    assert wages.eps_contribution == Decimal("1250")
    assert wages.employer_epf_share == Decimal("1750")


def test_an_imported_payslip_files_its_employer_pf_as_it_was() -> None:
    assert _pf_contribution(Payslip(pf_employer=Decimal("3250.00"))) == Decimal("3250.00")


def test_the_standard_starts_on_1_november_2026() -> None:
    assert date(2026, 11, 1) == STANDARD_PF_CHARGES_FROM
    assert pf_charges_rate({}, date(2026, 10, 31)) == Decimal(0)
    assert pf_charges_rate({}, date(2026, 11, 30)) == Decimal(1)
    assert pf_charges_rate({"employer_charges_rate": 0}, date(2026, 11, 30)) == Decimal(0)


@pytest.mark.parametrize("bad", ["abc", -1])
def test_an_unreadable_charges_rate_stops_the_run(bad) -> None:
    with pytest.raises(PayrollRuleError):
        pf_charges_rate({"employer_charges_rate": bad}, date(2026, 11, 30))


def test_the_rule_set_accepts_a_charges_rate() -> None:
    assert rule_problems("pf", {**PF25, "employer_charges_rate": "1"}) == []


@pytest.mark.parametrize("bad", ["abc", 101])
def test_the_rule_set_refuses_an_unreadable_charges_rate(bad) -> None:
    problems = rule_problems("pf", {**PF25, "employer_charges_rate": bad})
    assert problems and any("employer_charges_rate" in problem for problem in problems)
