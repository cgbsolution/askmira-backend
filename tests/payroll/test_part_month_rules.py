"""Part months as CGB's November 2026 register works them by hand.

Three differences between that register and AskMiraa's, each a rule:

- **Bonus, gratuity and typed PF/ESI were paid in full in a short month.** Their
  salary revisions saved "not pro-rated", and a revision already paid on is
  history. From November 2026 every workspace pro-rates them by the standard
  pay pro-rating, with no version of its own; a workspace's own version
  replaces the standard from its date. A month before November 2026
  recomputes exactly as it was paid.
- **Pro-rated amounts carried paise.** The register rounds each to the rupee, as
  the salary structure says; the standard (and a version saying "structure")
  does the same.
- **The PF ceiling for a part month.** From November 2026 every workspace
  pro-rates the ceiling for unpaid days: 20 of 30 days of a 25,000 ceiling is
  16,666.67, so PF is 2,000 and employer PF 2,167, not 3,000 and 3,250. A PF
  version saying `prorate_wage_ceiling: false` keeps the full ceiling; one
  naming `statutory_wage_ceiling` is never pro-rated below it. The ECR caps EPF
  (and EPS, EDLI) wages the same way.

Figures are November 2026's (30 days).
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.models.payroll import (
    ComponentType,
    EmployeeSalary,
    EmployeeSalaryComponent,
    RoundingMode,
)
from app.services.filings.wages import compute_ecr_wages
from app.services.payroll.engine import PayrollInput, PayrollRuleError, compute_payroll
from app.services.payroll.rule_sets import rule_problems
from app.services.payroll.statutory import month_pf_ceiling
from tests.payroll.conftest import rule_set, structure

PF25 = {
    "wage_ceiling": 25000,
    "employee_rate": 12,
    "employer_rate": 12,
    "eps_wage_ceiling": 25000,
    "edli_wage_ceiling": 25000,
    "eps_rate": 8.33,
    "apply_wage_ceiling": True,
    "contribution_rounding": "nearest_rupee",
}
ESI = {
    "wage_threshold": 21000,
    "employee_rate": "0.75",
    "employer_rate": "3.25",
    "contribution_rounding": "next_rupee",
}
CGB_CODES = [
    "BONUS",
    "GRATUITY",
    "BONUS_PROVISION",
    "GRATUITY_PROVISION",
    "PF_MANUAL",
    "PF_ER_MANUAL",
    "ESIC_MANUAL",
    "ESIC_ER_MANUAL",
]


def _line(code: str, kind: ComponentType, monthly: str, **flags) -> EmployeeSalaryComponent:
    return EmployeeSalaryComponent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        component_code=code,
        component_name=code.replace("_", " ").title(),
        component_type=kind,
        annual_amount=Decimal(monthly) * 12,
        monthly_amount=Decimal(monthly),
        taxable=flags.get("taxable", True),
        part_of_ctc=flags.get("part_of_ctc", True),
        pro_rate_on_lop=flags.get("pro_rate", True),
        counts_toward_pf=flags.get("pf", False),
        counts_toward_esi=flags.get("esi", False),
        display_order=flags.get("order", 0),
    )


E, D, C = ComponentType.EARNING, ComponentType.DEDUCTION, ComponentType.EMPLOYER_CONTRIBUTION


def cgb_salary(
    basic: str, hra: str, special: str, bonus: str, *extra: EmployeeSalaryComponent
) -> EmployeeSalary:
    """A CGB revision as the factoHR import saved it: Bonus not pro-rated."""
    salary = EmployeeSalary(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        employee_id=uuid.uuid4(),
        structure_id=uuid.uuid4(),
        ctc_annual=Decimal("0"),
        currency="INR",
        effective_from=date(2026, 10, 1),
    )
    salary.components.extend(
        [
            _line("BASIC", E, basic, pf=True, esi=True, order=1),
            _line("HRA", E, hra, esi=True, order=2),
            _line("SPECIAL", E, special, esi=True, order=3),
            _line("BONUS", E, bonus, pro_rate=False, order=4),
            *extra,
        ]
    )
    return salary


def proration(codes=None, rounding="structure", approved=True):
    return rule_set(
        "proration",
        {"pro_rate_codes": CGB_CODES if codes is None else codes, "rounding": rounding},
        approved=approved,
    )


#: A workspace's own version that switches the standard off: pay as each
#: revision saved, to the paisa, as before November 2026.
OFF = {"proration": None}


def november(salary, *, paid: int, pf=None, esi=None, rules=None, month=(2026, 11)):
    unpaid = Decimal(30 - paid)
    rule_sets = {"pf": rule_set("pf", pf or PF25)}
    if esi is not None:
        rule_sets["esi"] = rule_set("esi", esi)
    if rules is OFF:
        rules = {"proration": proration(codes=[], rounding="paise")}
    rule_sets.update(rules or {})
    # September 2026 has 30 days too, so a month before the standard compares
    # figure for figure.
    year, number = month
    return compute_payroll(
        PayrollInput(
            employee_salary=salary,
            period_start=date(year, number, 1),
            period_end=date(year, number, 30),
            working_days=Decimal(30),
            lop_days=unpaid,
            rule_sets=rule_sets,
        )
    )


def amount(result, code: str) -> Decimal:
    return next(line.amount for line in result.lines if line.code == code)


# ── Wage types the pay pro-rating rules name ────────────────────────────────


def sanjeev() -> EmployeeSalary:
    # CDL25-696's revision: Basic 20,834, HRA 8,334, Special 6,375, Bonus 1,735.
    return cgb_salary("20834", "8334", "6375", "1735")


def test_before_november_2026_a_bonus_saved_unprorated_is_paid_in_full() -> None:
    # What a month before the standard paid Sanjeev for 28 of 30 days: unchanged.
    result = november(sanjeev(), paid=28, month=(2026, 9))
    assert amount(result, "BONUS") == Decimal("1735.00")
    assert amount(result, "BASIC") == Decimal("19445.07")  # paise, as before
    assert result.gross_earnings == Decimal("34908.47")


def test_a_workspace_that_switches_the_standard_off_pays_as_each_revision_saved() -> None:
    result = november(sanjeev(), paid=28, rules=OFF)
    assert amount(result, "BONUS") == Decimal("1735.00")
    assert amount(result, "BASIC") == Decimal("19445.07")
    assert result.gross_earnings == Decimal("34908.47")


def test_with_no_version_of_its_own_every_workspace_gets_the_standard_from_november() -> None:
    # No pay pro-rating version entered or approved: November is the register's.
    result = november(sanjeev(), paid=28)
    assert amount(result, "BONUS") == Decimal("1619.00")
    assert amount(result, "BASIC") == Decimal("19445.00")
    assert result.gross_earnings == Decimal("34792.00")
    bonus = next(line for line in result.lines if line.code == "BONUS")
    assert "prorated 28/30 days" in bonus.basis and "standard pay pro-rating" in bonus.basis
    assert bonus.rule_set_id is None  # no version decided it
    basic = next(line for line in result.lines if line.code == "BASIC")
    assert "standard pay pro-rating" not in basic.basis  # Basic was pro-rated anyway
    # A full month is untouched.
    assert amount(november(sanjeev(), paid=30), "BONUS") == Decimal("1735.00")


def test_a_workspaces_own_version_replaces_the_standard() -> None:
    salary = cgb_salary(
        "20000",
        "8000",
        "10000",
        "1500",
        _line("GRATUITY", C, "962", pro_rate=False, taxable=False, order=5),
    )
    result = november(salary, paid=15, rules={"proration": proration(["BONUS"])})
    assert amount(result, "BONUS") == Decimal("750.00")
    assert amount(result, "GRATUITY") == Decimal("962.00")  # not named, so as saved


def test_with_the_rules_the_bonus_is_pro_rated_and_rounded_like_the_register() -> None:
    result = november(sanjeev(), paid=28, rules={"proration": proration()})
    # The register: ROUND(1735 / 30 * 28, 0) = 1,619; ROUND(20834 / 30 * 28, 0) = 19,445.
    assert amount(result, "BONUS") == Decimal("1619.00")
    assert amount(result, "BASIC") == Decimal("19445.00")
    assert amount(result, "HRA") == Decimal("7778.00")
    assert amount(result, "SPECIAL") == Decimal("5950.00")
    assert result.gross_earnings == Decimal("34792.00")  # the register's gross
    assert result.pf_employee == Decimal("2333.00")
    bonus = next(line for line in result.lines if line.code == "BONUS")
    assert "prorated 28/30 days" in bonus.basis and "to the rupee" in bonus.basis
    assert bonus.rule_set_id is not None


def test_a_full_month_is_untouched_by_the_rules() -> None:
    result = november(sanjeev(), paid=30, rules={"proration": proration()})
    assert amount(result, "BONUS") == Decimal("1735.00")
    assert amount(result, "BASIC") == Decimal("20834.00")
    assert all(line.rule_set_id is None for line in result.lines if line.code == "BONUS")


def test_rounding_follows_the_structure_when_it_keeps_paise() -> None:
    salary = sanjeev()
    salary.structure = structure(rounding_precision=2, rounding_mode=RoundingMode.HALF_UP)
    result = november(salary, paid=28, rules={"proration": proration()})
    assert amount(result, "BONUS") == Decimal("1619.33")
    assert amount(result, "BASIC") == Decimal("19445.07")


def test_paise_rounding_pro_rates_without_rounding_to_the_rupee() -> None:
    result = november(sanjeev(), paid=28, rules={"proration": proration(rounding="paise")})
    assert amount(result, "BONUS") == Decimal("1619.33")
    assert amount(result, "BASIC") == Decimal("19445.07")


def test_gratuity_and_its_provision_accrue_on_the_days_paid() -> None:
    salary = cgb_salary(
        "20000",
        "8000",
        "10000",
        "0",
        _line("GRATUITY", C, "962", pro_rate=False, taxable=False, order=5),
        _line("GRATUITY_PROVISION", C, "962", pro_rate=False, taxable=False, order=6),
    )
    without = november(salary, paid=15, rules=OFF)
    assert amount(without, "GRATUITY") == Decimal("962.00")
    for rules in ({"proration": proration()}, None):  # a version, or the standard
        result = november(salary, paid=15, rules=rules)
        assert amount(result, "GRATUITY") == Decimal("481.00")
        assert amount(result, "GRATUITY_PROVISION") == Decimal("481.00")


def test_an_unapproved_pro_rating_version_is_refused() -> None:
    with pytest.raises(PayrollRuleError, match="not been approved"):
        november(sanjeev(), paid=28, rules={"proration": proration(approved=False)})


# ── Typed PF and ESI amounts ────────────────────────────────────────────────


def _typed(code: str, monthly: str, kind: ComponentType = D) -> EmployeeSalaryComponent:
    return _line(code, kind, monthly, pro_rate=False, taxable=False, part_of_ctc=False, order=500)


def test_a_typed_pf_is_a_full_months_figure_without_the_rules() -> None:
    # Komal, 3 of 30 days on Basic 50,000 with PF typed at 3,000: paid in full.
    salary = cgb_salary("50000", "20000", "25000", "0", _typed("PF_MANUAL", "3000"))
    assert november(salary, paid=3, rules=OFF).pf_employee == Decimal("3000.00")
    assert november(salary, paid=3, month=(2026, 9)).pf_employee == Decimal("3000.00")
    # The standard pro-rates it, with the ceiling: 3,000 x 3/30 = 300, 12% of
    # the month's 2,500 share of the 25,000 ceiling.
    assert november(salary, paid=3).pf_employee == Decimal("300.00")


def test_a_typed_pf_is_pro_rated_but_never_below_the_legal_minimum() -> None:
    salary = cgb_salary("50000", "20000", "25000", "0", _typed("PF_MANUAL", "3000"))
    # Without a named floor the month's ceiling is 2,500: 3,000 x 3/30 = 300.
    assert november(salary, paid=3, rules={"proration": proration()}).pf_employee == Decimal(
        "300.00"
    )
    result = november(
        salary,
        paid=3,
        rules={"proration": proration()},
        pf=dict(PF25, statutory_wage_ceiling=15000),
    )
    # With a 15,000 floor named, PF is due on every rupee of the 5,000 Basic
    # paid: 12% of 5,000 = 600, not 300.
    assert amount(result, "BASIC") == Decimal("5000.00")
    assert result.pf_employee == Decimal("600.00")
    line = next(line for line in result.lines if line.code == "PF_EMPLOYEE")
    assert "prorated 3/30 days" in line.basis and "legal minimum" in line.basis


def test_a_typed_pf_above_the_legal_minimum_is_simply_pro_rated() -> None:
    salary = cgb_salary("50000", "20000", "25000", "0", _typed("PF_MANUAL", "3000"))
    result = november(salary, paid=23, rules={"proration": proration()})
    # 3,000 x 23/30 = 2,300: 12% of the month's 19,166.67 share of the ceiling.
    assert result.pf_employee == Decimal("2300.00")
    result = november(
        salary,
        paid=23,
        rules={"proration": proration()},
        pf=dict(PF25, eps_wage_ceiling=15000, edli_wage_ceiling=15000),
    )
    # Against a 15,000 legal ceiling the minimum is 1,800, so 2,300 stands.
    assert result.pf_employee == Decimal("2300.00")


def test_a_typed_zero_pf_stays_zero() -> None:
    salary = cgb_salary("15000", "6000", "4000", "0", _typed("PF_MANUAL", "0"))
    result = november(salary, paid=20, rules={"proration": proration()})
    assert result.pf_employee == Decimal("0.00")


def test_a_typed_employer_pf_is_pro_rated_too() -> None:
    salary = cgb_salary(
        "50000",
        "20000",
        "25000",
        "0",
        _typed("PF_MANUAL", "3000"),
        _typed("PF_ER_MANUAL", "3000", C),
    )
    result = november(salary, paid=29, rules={"proration": proration()})
    assert result.pf_employee == Decimal("2900.00")  # 3,000 x 29/30
    result = november(
        salary,
        paid=29,
        rules={"proration": proration()},
        pf=dict(PF25, eps_wage_ceiling=15000, edli_wage_ceiling=15000),
    )
    assert result.pf_employee == Decimal("2900.00")
    assert result.pf_employer == Decimal("2900.00")


def test_a_typed_esi_is_pro_rated_and_rounded_up_like_esic() -> None:
    salary = cgb_salary(
        "15000",
        "4000",
        "1000",
        "0",
        _typed("ESIC_MANUAL", "113"),
        _typed("ESIC_ER_MANUAL", "488", C),
    )
    without = november(salary, paid=26, esi=ESI, rules=OFF)
    assert without.esi_employee == Decimal("113.00")
    assert november(salary, paid=26, esi=ESI).esi_employee == Decimal("98.00")  # standard
    result = november(salary, paid=26, esi=ESI, rules={"proration": proration()})
    # 113 x 26/30 = 97.93 -> 98; 488 x 26/30 = 422.93 -> 423.
    assert result.esi_employee == Decimal("98.00")
    assert result.esi_employer == Decimal("423.00")


def test_typed_pt_and_tds_are_never_pro_rated() -> None:
    salary = cgb_salary(
        "20000", "8000", "10000", "0", _typed("PT_MANUAL", "200"), _typed("TDS_MANUAL", "1500")
    )
    result = november(
        salary, paid=10, rules={"proration": proration([*CGB_CODES, "PT_MANUAL", "TDS_MANUAL"])}
    )
    assert result.professional_tax == Decimal("200.00")
    assert result.tds == Decimal("1500.00")


# ── The PF ceiling in a part month ──────────────────────────────────────────

PRORATED_25 = dict(PF25, prorate_wage_ceiling=True, statutory_wage_ceiling=15000)


def test_from_november_the_ceiling_is_pro_rated_unless_the_rule_set_says_not() -> None:
    # Rahul: Basic 40,000, 23 of 30 days: 30,666.67 paid. The standard caps it
    # at 25,000 x 23/30 = 19,166.67, with no PF version saying so.
    salary = cgb_salary("40000", "16000", "20000", "0")
    result = november(salary, paid=23)
    assert result.pf_employee == Decimal("2300.00")
    assert result.pf_employer == Decimal("2492.00")
    line = next(line for line in result.lines if line.code == "PF_EMPLOYEE")
    assert "ceiling 25000 pro-rated for 23/30 days" in line.basis
    # A version that says no keeps the full ceiling; so does a month before
    # the standard, recomputed as it was paid.
    off = dict(PF25, prorate_wage_ceiling=False)
    assert november(salary, paid=23, pf=off).pf_employee == Decimal("3000.00")
    assert november(salary, paid=23, month=(2026, 9)).pf_employee == Decimal("3000.00")


def test_basic_above_the_ceiling_for_20_of_30_days_pays_2000_and_2167() -> None:
    # CDL23-424's revision: Basic 25,833, above the 25,000 ceiling. 20 of 30
    # days pays 17,222 Basic, capped at 25,000 x 20/30 = 16,666.67: PF is
    # 2,000 (3,000 x 20/30), employer PF 13% = 2,166.67, rounded up to 2,167.
    salary = cgb_salary("25833", "10334", "11007", "0")
    result = november(salary, paid=20)
    assert amount(result, "BASIC") == Decimal("17222.00")
    assert result.pf_employee == Decimal("2000.00")
    assert result.pf_employer == Decimal("2167.00")
    assert result.pf_employer_charges == Decimal("167.00")
    # A full month is still capped at 3,000 and 3,250.
    full = november(salary, paid=30)
    assert (full.pf_employee, full.pf_employer) == (Decimal("3000.00"), Decimal("3250.00"))
    # Typed on the Salary master as 3,000 and 3,250, the same month comes to the same.
    typed = cgb_salary(
        "25833",
        "10334",
        "11007",
        "0",
        _typed("PF_MANUAL", "3000"),
        _typed("PF_ER_MANUAL", "3250", C),
    )
    result = november(typed, paid=20)
    assert result.pf_employee == Decimal("2000.00")
    assert result.pf_employer == Decimal("2167.00")
    assert result.pf_employer_charges == Decimal("167.00")


def test_a_pro_rated_ceiling_follows_the_register() -> None:
    salary = cgb_salary("40000", "16000", "20000", "0")
    result = november(salary, paid=23, pf=PRORATED_25)
    assert result.pf_employee == Decimal("2300.00")  # 12% of 25,000 x 23/30
    # Employer: 13% (12% PF + 1% admin/EDLI) of the same 19,167, rounded up.
    assert result.pf_employer == Decimal("2492.00")
    assert result.pf_employer_charges == Decimal("192.00")
    line = next(line for line in result.lines if line.code == "PF_EMPLOYEE")
    assert "ceiling 25000 pro-rated for 23/30 days" in line.basis
    assert november(salary, paid=26, pf=PRORATED_25).pf_employee == Decimal("2600.00")
    assert november(salary, paid=29, pf=PRORATED_25).pf_employee == Decimal("2900.00")


def test_a_pro_rated_ceiling_never_goes_below_the_statutory_floor() -> None:
    # Gopal: Basic 35,000, 9 of 30 days: 10,500 paid, all of it PF wages.
    assert november(
        cgb_salary("35000", "14000", "17500", "0"), paid=9, pf=PRORATED_25
    ).pf_employee == Decimal("1260.00")
    # 12 days of Basic 60,000: 25,000 x 12/30 = 10,000, held at 15,000.
    result = november(cgb_salary("60000", "24000", "30000", "0"), paid=12, pf=PRORATED_25)
    assert result.pf_employee == Decimal("1800.00")
    line = next(line for line in result.lines if line.code == "PF_EMPLOYEE")
    assert "held at the statutory 15000" in line.basis


def test_without_a_named_floor_a_part_month_is_pro_rated_all_the_way() -> None:
    # CGB's rule set: EPS and EDLI ceilings of 25,000 too, no floor named.
    result = november(cgb_salary("40000", "16000", "20000", "0"), paid=23)
    assert result.pf_employee == Decimal("2300.00")
    # 12 days of Basic 60,000: 25,000 x 12/30 = 10,000, not held at 15,000.
    result = november(cgb_salary("60000", "24000", "30000", "0"), paid=12)
    assert result.pf_employee == Decimal("1200.00")


def test_month_pf_ceiling_needs_unpaid_days_and_the_switch_or_the_standard() -> None:
    full = Decimal(25000)
    november_end, september_end = date(2026, 11, 30), date(2026, 9, 30)

    def ceiling(rules, paid, period_end=november_end):
        return month_pf_ceiling(
            ceiling=full,
            rules=rules,
            paid_days=Decimal(paid),
            working_days=Decimal(30),
            period_end=period_end,
        ).ceiling

    assert ceiling(PRORATED_25, 30) == full
    # The standard from 1 Nov 2026, with nothing in the rules.
    assert ceiling(PF25, 23) == Decimal("19166.67")
    assert ceiling(PF25, 23, september_end) == full
    assert ceiling(PF25, 23, None) == full
    assert ceiling(dict(PF25, prorate_wage_ceiling=False), 23) == full
    # The switch on pro-rates a month before the standard too.
    assert ceiling(PRORATED_25, 23, september_end) == Decimal("19166.67")
    month = month_pf_ceiling(
        ceiling=full,
        rules=PRORATED_25,
        paid_days=Decimal("22.5"),
        working_days=Decimal(30),
        period_end=november_end,
    )
    assert month.ceiling == Decimal("18750.00") and month.prorated and not month.floored


def test_the_ecr_caps_epf_eps_and_edli_wages_at_the_months_ceiling() -> None:
    wages = compute_ecr_wages(
        rules=PRORATED_25,
        gross_earnings=Decimal("58266.67"),
        pf_wage_base=Decimal("30666.67"),
        pf_employee=Decimal("2300.00"),
        pf_employer=Decimal("2300.00"),
        lop_days=Decimal(7),
        paid_days=Decimal(23),
        working_days=Decimal(30),
    )
    assert wages.epf_wages == Decimal("19166.67")
    assert wages.eps_wages == Decimal("19166.67")
    assert wages.edli_wages == Decimal("19166.67")
    assert wages.eps_contribution == Decimal("1597.00")
    assert wages.employer_epf_share == Decimal("703.00")
    # Without the days the return reads the rule set's own ceiling, as before.
    plain = compute_ecr_wages(
        rules=PF25,
        gross_earnings=Decimal("58266.67"),
        pf_wage_base=Decimal("30666.67"),
        pf_employee=Decimal("3000.00"),
        pf_employer=Decimal("3000.00"),
        lop_days=Decimal(7),
    )
    assert plain.epf_wages == Decimal("25000.00")


def test_the_ecr_reads_the_standard_part_month_ceiling_from_november() -> None:
    # 20 of 30 days above the ceiling: payroll took 2,000, so the return files
    # EPF wages of 16,666.67, not 25,000, with no PF version saying so.
    def ecr(period_end):
        return compute_ecr_wages(
            rules=PF25,
            gross_earnings=Decimal("34444.00"),
            pf_wage_base=Decimal("17222.00"),
            pf_employee=Decimal("2000.00"),
            pf_employer=Decimal("2000.00"),
            lop_days=Decimal(10),
            paid_days=Decimal(20),
            working_days=Decimal(30),
            period_end=period_end,
        )

    wages = ecr(date(2026, 11, 30))
    assert wages.epf_wages == Decimal("16666.67")
    assert wages.eps_wages == Decimal("16666.67")
    assert wages.edli_wages == Decimal("16666.67")
    assert wages.eps_contribution + wages.employer_epf_share == Decimal("2000.00")
    # A month before the standard files on the full ceiling, as it was paid.
    assert ecr(date(2026, 10, 31)).epf_wages == Decimal("17222.00")


# ── What a version must look like to be entered ─────────────────────────────


def test_a_pay_pro_rating_version_is_checked_for_shape() -> None:
    assert rule_problems("proration", {"pro_rate_codes": CGB_CODES, "rounding": "structure"}) == []
    assert rule_problems("proration", {"pro_rate_codes": []}) == []
    assert rule_problems("proration", {"pro_rate_codes": "BONUS"})
    assert rule_problems("proration", {"pro_rate_codes": ["bonus"]})
    assert rule_problems("proration", {"pro_rate_codes": ["BONUS", "BONUS"]})
    assert rule_problems("proration", {"pro_rate_codes": ["BONUS"], "rounding": "rupee"})
    assert rule_problems("proration", {"pro_rate_codes": ["BONUS"], "extra": 1})


def test_the_pf_part_month_switches_are_checked() -> None:
    assert rule_problems("pf", PRORATED_25) == []
    assert rule_problems("pf", dict(PF25, prorate_wage_ceiling="yes"))
    assert rule_problems("pf", dict(PF25, statutory_wage_ceiling=30000))
    assert rule_problems("pf", dict(PF25, statutory_wage_ceiling="x"))
