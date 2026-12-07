"""Employer PF as a CTC shows it: what the salary's structure keeps inside the CTC.

A structure sets aside 13% (12% PF + 0.5% admin + 0.5% EDLI). From November
2026 payroll charges the same 13% (the standard admin/EDLI charges), so the
Salary master, the letter's annexure and the payslip all show it and the rows
add up to the CTC. The PF return still files the 12%: admin and EDLI charges
are not the employee's EPF.

The case is a real offer: CTC 24,000 a month on "50% Basic - Without Gratuity".
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.payroll import EmployeeSalary, PayrollRuleSet
from app.models.user import User
from app.schemas.payroll import (
    EmployeeSalaryCreate,
    SalaryComponentAmountInput,
    SalaryPreviewInput,
    SalaryTemplateInput,
    TakeHomeLineRead,
    TakeHomeRead,
)
from app.services.documents.annexure import build_annexure
from app.services.filings.wages import compute_ecr_wages
from app.services.payroll import salary_master, standard_setup, templates
from app.services.payroll import service as salary_service
from app.services.payroll.take_home import one_month
from tests.integration.conftest import requires_db

pytestmark = requires_db

FILE = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "salary_templates"
    / "ctc_calculator_50_basic_pf25000.json"
)
START = date(2026, 11, 23)
PF_RULES = {
    "wage_ceiling": 25000,
    "employee_rate": 12,
    "employer_rate": 12,
    "eps_wage_ceiling": 25000,
    "edli_wage_ceiling": 25000,
    "eps_rate": 8.33,
    "apply_wage_ceiling": True,
    "contribution_rounding": "nearest_rupee",
}
ESI_RULES = {
    "wage_threshold": 21000,
    "employee_rate": "0.75",
    "employer_rate": "3.25",
    "contribution_rounding": "next_rupee",
    "wage_base": "pf_wages",
}
#: What the template makes of 24,000 a month.
SPLIT = {"BASIC": "12000", "BONUS": "1000", "HRA": "4800", "SPECIAL": "4250"}


def _typed(amounts: dict[str, str]) -> list[SalaryComponentAmountInput]:
    return [
        SalaryComponentAmountInput(component_code=code, amount=Decimal(amount), basis="monthly")
        for code, amount in amounts.items()
    ]


async def _salary(
    session: AsyncSession,
    user: User,
    employee: Employee,
    *,
    amounts: dict[str, str] | None = None,
    ctc: str = "24000",
    pf_rules: dict | None = None,
) -> EmployeeSalary:
    await standard_setup.install_standard(session, user)
    for rule_type, rules in (("pf", pf_rules or PF_RULES), ("esi", ESI_RULES)):
        session.add(
            PayrollRuleSet(
                tenant_id=user.tenant_id,
                rule_type=rule_type,
                jurisdiction="IN",
                effective_from=date(2020, 1, 1),
                rules=rules,
                approved_at=datetime.now(UTC),
            )
        )
    await session.commit()
    raw = json.loads(FILE.read_text(encoding="utf-8"))["templates"][0]
    structure = await templates.create_template(
        session, user, SalaryTemplateInput.model_validate(raw)
    )
    return await salary_service.assign_salary(
        session,
        user,
        employee.id,
        EmployeeSalaryCreate(
            entry="manual",
            structure_id=structure.id,
            ctc_amount=Decimal(ctc),
            ctc_basis="monthly",
            effective_from=START,
            components=_typed({"PT_MANUAL": "200", **(amounts or SPLIT)}),
        ),
    )


async def _take_home(session: AsyncSession, user: User, employee: Employee) -> TakeHomeRead:
    [revision] = await salary_master.list_revisions(session, user, employee.id)
    assert revision.take_home is not None and revision.take_home.note is None
    return revision.take_home


def _employer_pf(take_home: TakeHomeRead) -> TakeHomeLineRead:
    return next(line for line in take_home.employer if line.code == "PF_EMPLOYER")


async def test_the_salary_master_shows_the_employer_pf_kept_in_the_ctc(
    session: AsyncSession, hr_user: User, employee: Employee
) -> None:
    await _salary(session, hr_user, employee)
    take_home = await _take_home(session, hr_user, employee)
    pf = _employer_pf(take_home)
    assert (pf.monthly, pf.annual) == (Decimal("1560.00"), Decimal("18720.00"))
    assert pf.basis == "13% of PF wages ₹12,000 (12% PF + 1% admin/EDLI)"
    assert take_home.employer_total == Decimal("1950.00")
    # The employee's side does not move.
    assert take_home.employee_total == Decimal("1730.00")
    assert take_home.monthly == Decimal("20320.00")


async def test_the_annexure_rows_add_up_to_the_ctc(
    session: AsyncSession, hr_user: User, employee: Employee
) -> None:
    salary = await _salary(session, hr_user, employee)
    annexure = await build_annexure(
        session, hr_user, employee, salary, as_of=START, header={"name": "Test"}
    )
    assert annexure["employer"][0] == ("Provident Fund", Decimal("1560"), Decimal("18720"))
    assert annexure["employer_total"] == (Decimal("1950"), Decimal("23400"))
    assert annexure["ctc"] == (Decimal("24000"), Decimal("288000"))
    for period in (0, 1):
        rows = annexure["gross"][period] + annexure["employer_total"][period]
        assert rows == annexure["ctc"][period]


async def test_the_preview_shows_the_same_employer_pf_while_hr_types(
    session: AsyncSession, hr_user: User, employee: Employee
) -> None:
    salary = await _salary(session, hr_user, employee)
    structure, resolved = await salary_service.preview_salary(
        session,
        hr_user,
        salary.structure_id,
        SalaryPreviewInput(
            entry="manual",
            ctc_amount=Decimal("24000"),
            ctc_basis="monthly",
            components=_typed(SPLIT),
        ),
    )
    take_home = await salary_service.preview_take_home(
        session, hr_user, structure, resolved, employee.id, START
    )
    assert _employer_pf(take_home).monthly == Decimal("1560.00")
    assert not session.new  # the unsaved salary never joins the session


async def test_payroll_charges_13_percent_and_the_pf_return_files_12(
    session: AsyncSession, hr_user: User, employee: Employee
) -> None:
    salary = await _salary(session, hr_user, employee)
    month = await one_month(session, hr_user, employee, salary, START)
    assert month.pf_employer == Decimal("1560.00")
    assert month.pf_employer_charges == Decimal("120.00")
    ecr = compute_ecr_wages(
        rules=PF_RULES,
        gross_earnings=month.gross_earnings,
        pf_wage_base=month.pf_wage_base,
        pf_employee=month.pf_employee,
        pf_employer=month.pf_employer - month.pf_employer_charges,
        lop_days=Decimal(0),
    )
    assert (ecr.eps_contribution, ecr.employer_epf_share) == (Decimal("1000"), Decimal("440"))


async def test_a_typed_employer_pf_is_never_replaced(
    session: AsyncSession, hr_user: User, employee: Employee
) -> None:
    await _salary(session, hr_user, employee, amounts={**SPLIT, "PF_ER_MANUAL": "1500"})
    pf = _employer_pf(await _take_home(session, hr_user, employee))
    assert pf.monthly == Decimal("1500.00")
    # The typed figure is the whole of it; 1/13 of it is admin/EDLI, not filed.
    assert pf.basis == "Typed on the Salary master (MANUAL row), of which ₹115 admin/EDLI (1%)"


async def test_a_salary_typed_with_room_for_12_percent_still_gets_payrolls_13(
    session: AsyncSession, hr_user: User, employee: Employee
) -> None:
    """Typed by hand with 12% set aside: payroll charges 13% all the same."""
    await _salary(session, hr_user, employee, amounts={**SPLIT, "SPECIAL": "4370"})
    pf = _employer_pf(await _take_home(session, hr_user, employee))
    assert pf.monthly == Decimal("1560.00")
    assert pf.basis == "13% of PF wages ₹12,000 (12% PF + 1% admin/EDLI)"


async def test_a_different_ceiling_is_not_called_admin_and_edli(
    session: AsyncSession, hr_user: User, employee: Employee
) -> None:
    """Basic 30,000: the structure keeps 13% of 25,000, payroll pays 13% of 15,000."""
    await _salary(
        session,
        hr_user,
        employee,
        ctc="60000",
        amounts={"BASIC": "30000", "HRA": "12000", "SPECIAL": "14750", "INSURANCE": "239"},
        pf_rules={
            **PF_RULES,
            "wage_ceiling": 15000,
            "eps_wage_ceiling": 15000,
            "edli_wage_ceiling": 15000,
        },
    )
    pf = _employer_pf(await _take_home(session, hr_user, employee))
    assert pf.monthly == Decimal("3250.00")
    assert pf.basis == (
        "Kept in the CTC by the salary structure; payroll contributes ₹1,950: "
        "13% of PF wages ₹15,000 (12% PF + 1% admin/EDLI)"
    )
