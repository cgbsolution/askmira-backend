"""Payroll pays the fixed salary, never the sales incentive, in every workspace.

A CTC of 16,00,000 with a sales incentive of 4,00,000 is a fixed salary of
12,00,000: the structure splits the 12,00,000 into monthly pay and the
incentive stays in the CTC as its own line, paid when earned through
Adjustments. These are the paths that used to split the whole 16,00,000:

- a salary worked out by the structure with the incentive typed beside it;
- an increment, which revises the salary from a new CTC alone;
- a promotion, which does the same through the lifecycle cascade.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.lifecycle import LifecycleEventType
from app.models.payroll import (
    CalculationType,
    ComponentType,
    EmployeeSalary,
    PayrollRuleSet,
    SalaryComponent,
    SalaryStructure,
    SalaryStructureComponent,
    WageGroup,
)
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.payroll import (
    EmployeeSalaryCreate,
    SalaryComponentAmountInput,
    SalaryTemplateInput,
)
from app.services.lifecycle import service as lifecycle_service
from app.services.payroll import standard_setup
from app.services.payroll import service as salary_service
from app.services.payroll import templates as template_service
from app.services.payroll.engine import PayrollInput, compute_payroll
from app.services.performance import service as performance
from tests.integration.conftest import requires_db
from tests.integration.test_performance_flow import make_employee, open_cycle

pytestmark = requires_db

TEMPLATE_FILE = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "salary_templates"
    / "ctc_calculator_50_basic_pf25000.json"
)


async def _structure(session: AsyncSession, tenant: Tenant) -> SalaryStructure:
    """Basic 40% of CTC, Special the balance; SALES INCENTIVE a wage type outside it."""
    basic = SalaryComponent(
        tenant_id=tenant.id,
        code="BASIC",
        name="Basic",
        component_type=ComponentType.EARNING,
        calculation_type=CalculationType.PERCENTAGE_OF,
        base_component_code="CTC",
        value=Decimal(40),
        counts_toward_pf=True,
        display_order=1,
    )
    special = SalaryComponent(
        tenant_id=tenant.id,
        code="SPECIAL",
        name="Special allowance",
        component_type=ComponentType.EARNING,
        calculation_type=CalculationType.BALANCE,
        display_order=9,
    )
    incentive = SalaryComponent(
        tenant_id=tenant.id,
        code="SALES_INCENTIVE",
        name="SALES INCENTIVE",
        component_type=ComponentType.EARNING,
        calculation_type=CalculationType.FIXED,
        value=Decimal(0),
        pro_rate_on_lop=False,
        wage_group=WageGroup.VARIABLE_EARNING.value,
        display_order=130,
    )
    session.add_all([basic, special, incentive])
    await session.flush()
    structure = SalaryStructure(
        tenant_id=tenant.id,
        name="Standard",
        effective_from=date(2025, 1, 1),
        applicable_grades=[],
        applicable_locations=[],
    )
    for index, item in enumerate((basic, special)):
        structure.components.append(
            SalaryStructureComponent(
                tenant_id=tenant.id, component_id=item.id, component=item, display_order=index
            )
        )
    session.add(structure)
    await session.commit()
    await session.refresh(structure)
    return structure


async def _salary_with_incentive(
    session, user, employee, structure, *, ctc="1600000", incentive="400000"
) -> EmployeeSalary:
    return await salary_service.assign_salary(
        session,
        user,
        employee.id,
        EmployeeSalaryCreate(
            structure_id=structure.id,
            ctc_annual=Decimal(ctc),
            effective_from=date(2025, 4, 1),
            components=[
                SalaryComponentAmountInput(
                    component_code="SALES_INCENTIVE", amount=Decimal(incentive), basis="annual"
                )
            ],
        ),
    )


async def _live(session: AsyncSession, employee_id: uuid.UUID) -> EmployeeSalary:
    salary = await session.scalar(
        select(EmployeeSalary)
        .options(selectinload(EmployeeSalary.components))
        .where(EmployeeSalary.employee_id == employee_id, EmployeeSalary.effective_to.is_(None))
        .execution_options(populate_existing=True)
    )
    assert salary is not None
    return salary


def _annual(salary: EmployeeSalary) -> dict[str, Decimal]:
    return {c.component_code: Decimal(str(c.annual_amount)) for c in salary.components}


#: Enough PF rules for the engine to compute a month; the PF itself is not tested here.
PF = {
    "wage_ceiling": 15000,
    "employee_rate": 12,
    "employer_rate": 12,
    "eps_wage_ceiling": 15000,
    "edli_wage_ceiling": 15000,
    "eps_rate": 8.33,
    "apply_wage_ceiling": True,
    "contribution_rounding": "nearest_rupee",
}


def _month_of_pay(salary: EmployeeSalary):
    pf = PayrollRuleSet(
        id=uuid.uuid4(),
        tenant_id=salary.tenant_id,
        rule_type="pf",
        jurisdiction="IN",
        version=1,
        effective_from=date(2020, 1, 1),
        rules=PF,
        approved_at=datetime.now(UTC),
    )
    return compute_payroll(
        PayrollInput(
            employee_salary=salary,
            period_start=date(2027, 5, 1),
            period_end=date(2027, 5, 31),
            working_days=Decimal(31),
            rule_sets={"pf": pf},
        )
    )


async def test_the_structure_splits_only_the_fixed_part_of_the_ctc(
    session: AsyncSession, tenant: Tenant, hr_user: User, legal_entity, location
) -> None:
    structure = await _structure(session, tenant)
    person = await make_employee(session, tenant, legal_entity, location, "FIX1")
    await _salary_with_incentive(session, hr_user, person, structure)

    salary = await _live(session, person.id)
    assert Decimal(str(salary.ctc_annual)) == Decimal("1600000.00")
    assert _annual(salary) == {
        "BASIC": Decimal("480000.00"),  # 40% of the fixed 12,00,000, not of 16,00,000
        "SPECIAL": Decimal("720000.00"),
        "SALES_INCENTIVE": Decimal("400000.00"),
    }
    pay = _month_of_pay(salary)
    assert "SALES_INCENTIVE" not in {line.code for line in pay.lines}
    assert pay.gross_earnings == Decimal("100000.00")  # 12,00,000 / 12


async def _saved_and_calculated(session, hr_user, person, structure):
    """The salary saved from 16,00,000 with a 4,00,000 incentive, and Calculate's split."""
    await _salary_with_incentive(session, hr_user, person, structure)
    calculated = await template_service.calculate_saved(
        session,
        hr_user,
        structure.id,
        Decimal("1600000"),
        "annual",
        variable=(Decimal("400000"), "annual"),
    )
    salary = await _live(session, person.id)
    saved = _annual(salary)
    assert saved.pop("SALES_INCENTIVE") == Decimal("400000.00")
    assert Decimal(str(salary.ctc_annual)) == Decimal("1600000.00")
    expected = {
        line.component_code: line.annual
        for line in calculated.lines
        if line.annual and line.component_code in saved
    }
    assert expected and {code: saved[code] for code in expected} == expected
    assert "SALES_INCENTIVE" not in {line.code for line in _month_of_pay(salary).lines}
    return saved


async def test_the_standard_structure_splits_a_ctc_as_calculate_does(
    session: AsyncSession, tenant: Tenant, hr_user: User, legal_entity, location
) -> None:
    await standard_setup.install_standard(session, hr_user)
    structure = await session.scalar(select(SalaryStructure).where(SalaryStructure.active))
    assert structure is not None
    person = await make_employee(session, tenant, legal_entity, location, "FIX2")
    saved = await _saved_and_calculated(session, hr_user, person, structure)
    assert saved["BASIC"] == Decimal("600000.00")  # 50% of the fixed 12,00,000


async def test_a_ctc_template_splits_a_ctc_as_calculate_does(
    session: AsyncSession, tenant: Tenant, hr_user: User, legal_entity, location
) -> None:
    await standard_setup.install_standard(session, hr_user)
    raw = json.loads(TEMPLATE_FILE.read_text(encoding="utf-8"))["templates"][0]
    structure = await template_service.create_template(
        session, hr_user, SalaryTemplateInput.model_validate(raw)
    )
    assert structure.is_template
    person = await make_employee(session, tenant, legal_entity, location, "FIX7")
    saved = await _saved_and_calculated(session, hr_user, person, structure)
    # Split on the whole 16,00,000, Basic alone would be about 8,00,000.
    assert saved["BASIC"] < Decimal("620000")
    in_ctc = sum(saved.values(), start=Decimal(0))
    assert in_ctc <= Decimal("1200000"), "the fixed lines never pass the fixed CTC"


async def test_an_incentive_that_is_the_whole_ctc_is_refused(
    session: AsyncSession, tenant: Tenant, hr_user: User, legal_entity, location
) -> None:
    structure = await _structure(session, tenant)
    person = await make_employee(session, tenant, legal_entity, location, "FIX3")
    with pytest.raises(HTTPException) as caught:
        await _salary_with_incentive(
            session, hr_user, person, structure, ctc="400000", incentive="400000"
        )
    assert caught.value.status_code == 422
    assert "SALES INCENTIVE" in caught.value.detail


async def test_an_increment_keeps_the_incentive_and_raises_only_the_fixed_salary(
    session: AsyncSession, tenant: Tenant, hr_user: User, legal_entity, location
) -> None:
    structure = await _structure(session, tenant)
    person = await make_employee(session, tenant, legal_entity, location, "FIX4")
    await _salary_with_incentive(session, hr_user, person, structure)
    cycle = await open_cycle(session, hr_user)  # effective 1 Apr 2027
    out = await performance.recommend_increment(
        session,
        hr_user,
        cycle_id=cycle.id,
        employee_id=person.id,
        rating_label="Meets",
        current_ctc=None,
        percentage=Decimal("6"),
    )
    await performance.decide_recommendation(
        session,
        hr_user,
        recommendation_id=uuid.UUID(out["recommendation_id"]),
        approve=True,
        note="Approved.",
    )
    result = await performance.release_letters(
        session, hr_user, cycle_id=cycle.id, today=date(2027, 3, 25)
    )
    assert result["applied"]["applied"] == 1

    salary = await _live(session, person.id)
    assert salary.effective_from == date(2027, 4, 1)
    assert Decimal(str(salary.ctc_annual)) == Decimal("1696000.00")  # 16,00,000 + 6%
    assert _annual(salary) == {
        "BASIC": Decimal("518400.00"),  # 40% of the fixed 12,96,000
        "SPECIAL": Decimal("777600.00"),
        "SALES_INCENTIVE": Decimal("400000.00"),
    }
    pay = _month_of_pay(salary)
    assert "SALES_INCENTIVE" not in {line.code for line in pay.lines}
    assert pay.gross_earnings == Decimal("108000.00")  # 12,96,000 / 12


async def test_a_promotion_keeps_the_incentive_and_raises_only_the_fixed_salary(
    session: AsyncSession, tenant: Tenant, hr_user: User, legal_entity, location
) -> None:
    structure = await _structure(session, tenant)
    person = await make_employee(session, tenant, legal_entity, location, "FIX5", grade="L4")
    await _salary_with_incentive(session, hr_user, person, structure)
    today = date(2026, 9, 7)
    event = await lifecycle_service.raise_event(
        session,
        hr_user,
        employee_id=person.id,
        event_type=LifecycleEventType.PROMOTION,
        effective_from=today,
        new_values={"grade": "L5"},
        reason="Promotion.",
        new_ctc_annual=Decimal("2000000"),
        today=today,
    )
    await lifecycle_service.approve_event(session, hr_user, event_id=event.id, today=today)
    await session.commit()
    result = await lifecycle_service.effect_event(session, hr_user, event_id=event.id, on=today)
    await session.commit()
    assert "salary revision" in result["applied"]

    salary = await _live(session, person.id)
    assert Decimal(str(salary.ctc_annual)) == Decimal("2000000.00")
    assert _annual(salary) == {
        "BASIC": Decimal("640000.00"),  # 40% of the fixed 16,00,000
        "SPECIAL": Decimal("960000.00"),
        "SALES_INCENTIVE": Decimal("400000.00"),
    }
    assert _month_of_pay(salary).gross_earnings == Decimal("133333.00")  # 16,00,000 / 12, to rupees


async def test_a_person_without_an_incentive_is_split_on_the_whole_ctc(
    session: AsyncSession, tenant: Tenant, hr_user: User, legal_entity, location
) -> None:
    structure = await _structure(session, tenant)
    person = await make_employee(session, tenant, legal_entity, location, "FIX6")
    await salary_service.assign_salary(
        session,
        hr_user,
        person.id,
        EmployeeSalaryCreate(
            structure_id=structure.id,
            ctc_annual=Decimal("1200000"),
            effective_from=date(2025, 4, 1),
        ),
    )
    salary = await _live(session, person.id)
    assert _annual(salary) == {"BASIC": Decimal("480000.00"), "SPECIAL": Decimal("720000.00")}
    assert _month_of_pay(salary).gross_earnings == Decimal("100000.00")
