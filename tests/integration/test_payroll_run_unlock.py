"""Unlocking a locked payroll run, against a real database.

An admin takes an approved run back to "computed, not locked", with a reason
and fresh proof of identity, to fix something (a salary added late) and lock it
again. What approval did is undone: the loan instalment comes off the ledger,
the adjustment is due again, the bonus is unpaid, the regime election is open.
It is refused once anything outside the run relies on its figures (published,
paid, a later month locked, a run of the month on top of it), for a run imported
as paid, for anybody but an admin, and for another workspace.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.models.audit import AuditLog
from app.models.loans import (
    InterestType,
    LoanAccount,
    LoanRepayment,
    LoanScheme,
    LoanStatus,
    LoanType,
)
from app.models.org import Location
from app.models.payroll import (
    RUN_ORIGIN_IMPORTED,
    BonusComputation,
    BonusStatus,
    PayrollRuleSet,
    PayrollRun,
    PayrollRunStatus,
    PayrollRunType,
    Payslip,
)
from app.models.payroll_inputs import (
    AdjustmentCategory,
    AdjustmentKind,
    AdjustmentRecurrence,
    AdjustmentStatus,
    PayrollAdjustment,
    PayrollAdjustmentApplication,
)
from app.models.tax import TaxRegime, TaxRegimeElection
from app.models.user import User, UserRole
from app.schemas.payroll import EmployeeSalaryCreate
from app.services.payroll import payslips as payslip_service
from app.services.payroll import run as run_service
from app.services.payroll import service as salary_service
from app.services.payroll import statutory_service
from app.services.payroll import unlock as unlock_service
from app.services.payroll.inputs import PROVIDERS
from tests.integration import platform_support
from tests.integration.conftest import requires_db
from tests.integration.platform_support import bearer
from tests.integration.test_payroll_run_flow import (  # noqa: F401  (fixture)
    _approved_rules,
    _lock,
    _open_run,
    _person,
    org,
)

pytestmark = requires_db

client = platform_support.client

PASSWORD = "Correct-Horse-42"
UNLOCK = "payroll.run_unlock"


async def _locked(session: AsyncSession, org, month: int) -> PayrollRun:  # noqa: F811
    """A month computed by the maker and approved (locked) by the checker."""
    run = await _open_run(session, org, month)
    await run_service.compute_run(session, org["maker"], run.id)
    return await run_service.approve_run(session, org["checker"], run.id)


async def _refused(session: AsyncSession, org, run_id: uuid.UUID, user: User | None = None):  # noqa: F811
    with pytest.raises(HTTPException) as exc:
        await unlock_service.unlock_run(
            session, user or org["maker"], run_id, reason="Salary added late"
        )
    await _rolled_back(session, org)
    return exc.value


async def _rolled_back(session: AsyncSession, org) -> None:  # noqa: F811
    """A refusal is rolled back, which expires everything loaded."""
    await session.rollback()
    for who in ("maker", "checker", "meera", "meera_emp", "ravi_emp", "structure"):
        await session.refresh(org[who])


def test_every_input_source_approval_consumes_is_put_back_by_an_unlock() -> None:
    assert {provider.source_type for provider in PROVIDERS} == (
        unlock_service.RELEASED_SOURCE_TYPES
    ), "a new input source needs its own undo in app/services/payroll/unlock.py"


async def test_an_admin_unlocks_a_locked_run_fixes_it_and_locks_it_again(
    session: AsyncSession,
    org,  # noqa: F811
    location: Location,
) -> None:
    await _approved_rules(session, org)
    # A joiner whose salary was not in when April was computed: left off, and locked.
    late, _ = await _person(
        session, org["tenant"], org["entity"], location, code="LATE", role=UserRole.EMPLOYEE
    )
    late_id = late.id
    session.add(_lock(org["tenant"], org["maker"], 2026, 4))
    await session.commit()
    run = await _locked(session, org, 4)
    run_id, checker_id = run.id, org["checker"].id
    assert run.status is PayrollRunStatus.APPROVED
    assert run.employee_count == 4
    assert any(n.get("key") == "no_salary" for n in run.input_notices)

    # Locked: no recompute, no delete, and the read says it can be unlocked.
    with pytest.raises(HTTPException):
        await run_service.compute_run(session, org["maker"], run_id)
    await _rolled_back(session, org)
    run = await session.get(PayrollRun, run_id)
    await session.refresh(run)
    read = await payslip_service.run_read(session, org["maker"], run)
    assert (read.caller_may_unlock, read.unlock_blockers) == (True, [])
    # A sub-admin is not offered it.
    assert (await payslip_service.run_read(session, org["checker"], run)).caller_may_unlock is False

    # A reason is required.
    for blank in ("", "   "):
        with pytest.raises(HTTPException) as exc:
            await unlock_service.unlock_run(session, org["maker"], run_id, reason=blank)
        assert exc.value.status_code == 422
        await _rolled_back(session, org)

    unlocked = await unlock_service.unlock_run(
        session, org["maker"], run_id, reason="  Ravi's April revision was keyed in late  "
    )
    assert unlocked.status is PayrollRunStatus.PENDING_REVIEW
    assert (unlocked.approved_at, unlocked.approved_by_user_id) == (None, None)
    assert unlocked.unlock_reason == "Ravi's April revision was keyed in late"
    assert unlocked.unlocked_by_user_id == org["maker"].id
    assert unlocked.unlocked_at is not None and unlocked.unlock_count == 1

    audit = (
        await session.scalars(
            select(AuditLog).where(
                AuditLog.entity_id == run_id, AuditLog.entity_type == "payroll_run"
            )
        )
    ).all()
    [row] = [row for row in audit if row.changes.get("step") == "unlock"]
    assert row.changes["reason"] == "Ravi's April revision was keyed in late"
    assert row.changes["previously"]["approved_by_user_id"] == str(checker_id)
    assert row.actor_user_id == org["maker"].id

    # Not locked any more: unlocking again is refused, with nothing written.
    again = await _refused(session, org, run_id)
    assert again.status_code == 409 and "not locked" in again.detail

    # The fix the lock was in the way of: the joiner's salary, keyed in late,
    # dated inside the month, and a recompute that now pays them.
    await salary_service.assign_salary(
        session,
        org["maker"],
        late_id,
        EmployeeSalaryCreate(
            structure_id=org["structure"].id,
            ctc_annual=Decimal("480000"),
            effective_from=date(2026, 4, 1),
        ),
    )
    recomputed = await run_service.compute_run(session, org["maker"], run_id)
    assert recomputed.employee_count == 5
    assert not any(n.get("key") == "no_salary" for n in recomputed.input_notices)
    assert await session.scalar(
        select(Payslip.id).where(Payslip.run_id == run_id, Payslip.employee_id == late_id)
    )

    # Maker-checker still holds after the unlock: the maker recomputed it.
    with pytest.raises(HTTPException) as exc:
        await run_service.approve_run(session, org["maker"], run_id)
    assert exc.value.status_code == 403
    await _rolled_back(session, org)
    relocked = await run_service.approve_run(session, org["checker"], run_id)
    assert relocked.status is PayrollRunStatus.APPROVED
    # The unlock stays on the run after it is locked again.
    assert relocked.unlock_count == 1 and relocked.unlock_reason is not None


async def test_unlocking_puts_back_everything_approval_marked_paid(
    session: AsyncSession,
    org,  # noqa: F811
) -> None:
    await _approved_rules(session, org)
    tenant_id = org["tenant"].id
    scheme = LoanScheme(
        tenant_id=tenant_id,
        name="Salary advance",
        loan_type=LoanType.SALARY_ADVANCE,
        interest_type=InterestType.INTEREST_FREE,
        max_tenure_months=12,
        minimum_net_pay=Decimal("10000"),
    )
    session.add(scheme)
    await session.flush()
    # Disbursed, nothing recovered yet; and a last instalment that closes another.
    loan = LoanAccount(
        tenant_id=tenant_id,
        employee_id=org["ravi_emp"].id,
        scheme_id=scheme.id,
        status=LoanStatus.DISBURSED,
        principal=Decimal("12000"),
        interest_type=InterestType.INTEREST_FREE,
        tenure_months=12,
        emi_amount=Decimal("1000"),
        outstanding_principal=Decimal("12000"),
    )
    last = LoanAccount(
        tenant_id=tenant_id,
        employee_id=org["meera_emp"].id,
        scheme_id=scheme.id,
        status=LoanStatus.ACTIVE,
        principal=Decimal("6000"),
        interest_type=InterestType.INTEREST_FREE,
        tenure_months=6,
        emi_amount=Decimal("1000"),
        outstanding_principal=Decimal("800"),
        carried_forward=Decimal("0"),
    )
    incentive = PayrollAdjustment(
        tenant_id=tenant_id,
        employee_id=org["meera_emp"].id,
        kind=AdjustmentKind.EARNING,
        category=AdjustmentCategory.INCENTIVE,
        name="Q1 incentive",
        amount=Decimal("5000"),
        recurrence=AdjustmentRecurrence.ONE_TIME,
        start_year=2026,
        start_month=4,
        reason="Q1 target met",
        status=AdjustmentStatus.APPROVED,
    )
    election = TaxRegimeElection(
        tenant_id=tenant_id,
        employee_id=org["meera_emp"].id,
        financial_year="2026-27",
        regime=TaxRegime.NEW,
        elected_at=datetime.now(UTC),
    )
    bonus_rules = PayrollRuleSet(
        tenant_id=tenant_id,
        rule_type="bonus",
        jurisdiction="IN",
        version=1,
        effective_from=date(2025, 4, 1),
        rules={"note": "fixture"},
        approved_at=datetime.now(UTC),
    )
    session.add_all([loan, last, incentive, election, bonus_rules])
    await session.flush()
    # A repayment recorded before this run: the closing loan has been recovering.
    session.add(
        LoanRepayment(
            tenant_id=tenant_id,
            loan_account_id=last.id,
            period="2026-03",
            amount=Decimal("1000"),
            principal_component=Decimal("1000"),
            closing_balance=Decimal("800"),
            reason="March",
        )
    )
    bonus = BonusComputation(
        tenant_id=tenant_id,
        employee_id=org["ravi_emp"].id,
        financial_year="2025-2026",
        rule_set_id=bonus_rules.id,
        is_eligible=True,
        eligible_wage=Decimal("7000"),
        days_worked=Decimal(300),
        total_working_days=Decimal(300),
        percentage=Decimal("8.33"),
        amount=Decimal("7000.00"),
        status=BonusStatus.APPROVED,
    )
    session.add(bonus)
    session.add(_lock(org["tenant"], org["maker"], 2026, 4))
    await session.commit()

    run = await _open_run(session, org, 4)
    await statutory_service.disburse_bonus(
        session, org["maker"], financial_year="2025-2026", paid_on=date(2026, 4, 30), run_id=run.id
    )
    await session.commit()
    await run_service.compute_run(session, org["maker"], run.id)
    run = await run_service.approve_run(session, org["checker"], run.id)
    run_id = run.id
    for row in (loan, last, incentive, election, bonus):
        await session.refresh(row)

    # What approval marked paid.
    assert Decimal(str(loan.outstanding_principal)) == Decimal("11000.00")
    assert loan.status is LoanStatus.ACTIVE
    assert last.status is LoanStatus.CLOSED and last.closed_at is not None
    assert incentive.status is AdjustmentStatus.COMPLETED
    assert Decimal(str(incentive.amount_applied)) == Decimal("5000.00")
    assert bonus.status is BonusStatus.PAID and bonus.paid_on is not None
    assert election.locked_at == run.approved_at

    unlocked = await unlock_service.unlock_run(
        session, org["maker"], run_id, reason="Incentive amount was wrong"
    )
    assert unlocked.status is PayrollRunStatus.PENDING_REVIEW
    for row in (loan, last, incentive, election, bonus):
        await session.refresh(row)

    # All of it is due again, exactly as before approval.
    assert (
        await session.scalar(select(LoanRepayment.id).where(LoanRepayment.payroll_run_id == run_id))
        is None
    )
    assert Decimal(str(loan.outstanding_principal)) == Decimal("12000.00")
    assert Decimal(str(loan.carried_forward)) == Decimal("0")
    assert loan.status is LoanStatus.DISBURSED
    assert Decimal(str(last.outstanding_principal)) == Decimal("800.00")
    assert (last.status, last.closed_at) == (LoanStatus.ACTIVE, None)
    assert incentive.status is AdjustmentStatus.APPROVED
    assert Decimal(str(incentive.amount_applied)) == Decimal("0")
    assert (
        await session.scalar(
            select(PayrollAdjustmentApplication.id).where(
                PayrollAdjustmentApplication.run_id == run_id
            )
        )
        is None
    )
    assert (bonus.status, bonus.paid_on, bonus.paid_in_run_id) == (
        BonusStatus.APPROVED,
        None,
        run_id,
    ), "still scheduled into the run, not paid by it"
    assert election.locked_at is None

    released = next(
        row.changes["released"]
        for row in (
            await session.scalars(select(AuditLog).where(AuditLog.entity_id == run_id))
        ).all()
        if row.changes.get("step") == "unlock"
    )
    assert released == {
        "loan_instalments": 2,
        "adjustments": 1,
        "statutory_bonus": 1,
        "tax_regime_elections": 1,
    }

    # Approving again consumes each of them once more, as the first time.
    run = await run_service.approve_run(session, org["checker"], run_id)
    for row in (loan, last, incentive, bonus):
        await session.refresh(row)
    assert Decimal(str(loan.outstanding_principal)) == Decimal("11000.00")
    assert last.status is LoanStatus.CLOSED
    assert incentive.status is AdjustmentStatus.COMPLETED
    assert bonus.status is BonusStatus.PAID


async def test_a_run_published_paid_or_imported_cannot_be_unlocked(
    session: AsyncSession,
    org,  # noqa: F811
) -> None:
    await _approved_rules(session, org)
    session.add(_lock(org["tenant"], org["maker"], 2026, 4))
    await session.commit()
    run = await _locked(session, org, 4)
    run_id = run.id

    await run_service.publish_run(session, org["checker"], run_id)
    refused = await _refused(session, org, run_id)
    assert refused.status_code == 409
    assert "published to employees" in refused.detail
    run = await session.get(PayrollRun, run_id)
    await session.refresh(run)
    read = await payslip_service.run_read(session, org["maker"], run)
    assert any("published" in reason for reason in read.unlock_blockers)

    await run_service.mark_paid(session, org["checker"], run_id)
    refused = await _refused(session, org, run_id)
    assert refused.status_code == 409 and "marked paid" in refused.detail

    run = await session.get(PayrollRun, run_id)
    await session.refresh(run)
    run.status, run.published_at, run.origin = (
        PayrollRunStatus.APPROVED,
        None,
        RUN_ORIGIN_IMPORTED,
    )
    await session.commit()
    refused = await _refused(session, org, run_id)
    assert refused.status_code == 409 and "imported" in refused.detail
    run = await session.get(PayrollRun, run_id)
    await session.refresh(run)
    assert run.status is PayrollRunStatus.APPROVED and run.unlock_count == 0


async def test_a_later_locked_month_is_unlocked_first(session: AsyncSession, org) -> None:  # noqa: F811
    await _approved_rules(session, org)
    for month in (4, 5):
        session.add(_lock(org["tenant"], org["maker"], 2026, month))
    await session.commit()
    april = await _locked(session, org, 4)
    may = await _locked(session, org, 5)
    april_id, may_id = april.id, may.id

    refused = await _refused(session, org, april_id)
    assert refused.status_code == 409
    assert "May 2026 payroll is locked too" in refused.detail

    await unlock_service.unlock_run(session, org["maker"], may_id, reason="May first")
    april = await unlock_service.unlock_run(session, org["maker"], april_id, reason="Then April")
    assert april.status is PayrollRunStatus.PENDING_REVIEW


async def test_a_run_of_the_month_on_top_of_it_blocks_the_unlock(
    session: AsyncSession,
    org,  # noqa: F811
) -> None:
    await _approved_rules(session, org)
    session.add(_lock(org["tenant"], org["maker"], 2026, 4))
    await session.commit()
    regular = await _locked(session, org, 4)
    regular_id = regular.id
    off_cycle = await run_service.create_run(
        session,
        org["maker"],
        legal_entity_id=org["entity"].id,
        period_year=2026,
        period_month=4,
        run_type=PayrollRunType.OFF_CYCLE,
        employee_ids=[org["meera_emp"].id],
        reason="Late incentive",
    )
    off_cycle_id = off_cycle.id

    refused = await _refused(session, org, regular_id)
    assert refused.status_code == 409
    assert "open off-cycle run for April 2026" in refused.detail

    await run_service.delete_run(session, org["maker"], off_cycle_id)
    unlocked = await unlock_service.unlock_run(
        session, org["maker"], regular_id, reason="Recompute April"
    )
    assert unlocked.status is PayrollRunStatus.PENDING_REVIEW


async def test_a_salary_dated_inside_an_unlocked_month_can_be_keyed_in(
    session: AsyncSession,
    org,  # noqa: F811
) -> None:
    """The case the button exists for: somebody left off for want of a salary."""
    await _approved_rules(session, org)
    session.add(_lock(org["tenant"], org["maker"], 2026, 4))
    await session.commit()
    run = await _locked(session, org, 4)
    run_id, ravi_id = run.id, org["ravi_emp"].id
    april = date(2026, 4, 1)
    # Locked, April is history to the salary screens: a revision there is an arrear.
    assert await salary_service.paid_months_since(session, org["maker"], ravi_id, april) == [
        "2026-04"
    ]

    await unlock_service.unlock_run(session, org["maker"], run_id, reason="Salary added late")
    assert await salary_service.paid_months_since(session, org["maker"], ravi_id, april) == []


# ── Through the API ─────────────────────────────────────────────────────────


async def _step_up(client, user) -> None:
    challenge = (
        await client.post(
            "/api/v1/opsec/step-up", json={"action_key": UNLOCK}, headers=bearer(user)
        )
    ).json()
    if challenge.get("satisfied"):
        return
    proved = await client.post(
        f"/api/v1/opsec/step-up/{challenge['challenge_id']}",
        json={"password": PASSWORD},
        headers=bearer(user),
    )
    assert proved.json()["satisfied"] is True, proved.text


async def test_only_an_admin_unlocks_through_the_api_after_proving_who_they_are(
    client,
    session: AsyncSession,
    org,  # noqa: F811
    other_hr_user: User,
) -> None:
    await _approved_rules(session, org)
    session.add(_lock(org["tenant"], org["maker"], 2026, 4))
    await session.commit()
    run = await _locked(session, org, 4)
    url = f"/api/v1/payroll/runs/{run.id}"
    org["maker"].password_hash = hash_password(PASSWORD)
    await session.commit()
    body = {"reason": "Salary added late"}

    detail = (await client.get(url, headers=bearer(org["maker"]))).json()
    assert (detail["caller_may_unlock"], detail["unlock_blockers"]) == (True, [])

    # A sub-admin and an employee are refused; another workspace cannot see the run.
    for who in (org["checker"], org["meera"]):
        refused = await client.post(f"{url}/unlock", json=body, headers=bearer(who))
        assert refused.status_code == 403, refused.text
    stranger = await client.post(f"{url}/unlock", json=body, headers=bearer(other_hr_user))
    assert stranger.status_code in (403, 404), stranger.text
    # A reason of a word or less is refused before anything else.
    short = await client.post(f"{url}/unlock", json={"reason": " "}, headers=bearer(org["maker"]))
    assert short.status_code == 422

    asked = await client.post(f"{url}/unlock", json=body, headers=bearer(org["maker"]))
    assert asked.status_code == 428, asked.text
    assert asked.headers["X-Step-Up-Action"] == UNLOCK
    assert (await client.get(url, headers=bearer(org["maker"]))).json()["status"] == "approved"

    await _step_up(client, org["maker"])
    done = await client.post(f"{url}/unlock", json=body, headers=bearer(org["maker"]))
    assert done.status_code == 200, done.text
    unlocked = done.json()
    assert unlocked["status"] == "pending_review"
    assert unlocked["unlock_reason"] == "Salary added late"
    assert unlocked["unlocked_by_name"] == org["maker"].full_name
    assert unlocked["unlock_count"] == 1
    assert unlocked["approved_at"] is None
