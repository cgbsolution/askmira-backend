"""Unlocking an approved payroll run: the one way back from the lock.

Approval is the lock (`run.py`). Until anything outside the run has gone out on
its figures, an admin can take it back to "computed, not locked", with a reason:
to add somebody's salary, correct an attendance mark, and recompute. Everything
approval did is undone in the same transaction, so the run can be recomputed,
deleted or approved again as if it had never been locked:

- every input approval marked paid is due again: loan instalments come off the
  ledger (the balance, carried-forward amount and status go back to what they
  were), adjustments lose this month's payment, and overtime, shift allowances,
  arrears, statutory bonus, leave encashment, referral bonuses, reward and ESOP
  perquisites and travel-advance recoveries are unpaid again;
- a tax regime election this approval locked, and no other locked run used, is
  open again.

The run keeps the last unlock (when, by whom, why) and a count; the audit log
keeps each one, so an unlock is as visible as the lock.

It is refused, saying what to do instead, once something relies on the figures:

- the payslips were published to employees, or emailed to them in bulk;
- the run was marked paid, or a salary payment file was prepared from it;
- its journal was posted to the books;
- a PF, ESIC, Professional Tax or 24Q return for the period was filed, or TDS on
  its payslips was mapped to a challan;
- a later month of the same company is locked (its tax and year-to-date figures
  were worked from this one), or another run of the month pays on top of it;
- arrears were worked out against it;
- it paid claims with salary (before December 2026), which the claims' own
  records, and Expense Genie, show as paid;
- a loan it recovered has had a repayment recorded since, or was written off.

Each of those is a fact outside the run that unlocking would make untrue. A
correction after them is an arrears or off-cycle run, as before.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, Request, status
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import tenant_scoped
from app.core.step_up import Confirm
from app.models.accounting import PayrollJournalPosting
from app.models.arrears import ArrearBatch, ArrearLine, ArrearStatus
from app.models.audit import AuditAction
from app.models.disbursement import DisbursementBatch
from app.models.esop import EsopExercise
from app.models.exit_benefits import EncashmentRequest, EncashmentStatus, GratuityPayout
from app.models.expenses import AdvanceSettlement, ExpenseClaim
from app.models.filings import FilingRecord, FilingStatus, ReturnType, TdsChallanMapping
from app.models.linked_claims import LinkedClaimPayment
from app.models.loans import LoanAccount, LoanRepayment, LoanStatus, ReimbursementClaim
from app.models.payroll import (
    BonusComputation,
    BonusStatus,
    PayrollRun,
    PayrollRunStatus,
    PayrollRunType,
    Payslip,
)
from app.models.payroll_inputs import (
    AdjustmentStatus,
    OvertimeEntry,
    OvertimeStatus,
    PayrollAdjustment,
    PayrollAdjustmentApplication,
    ShiftAllowancePayment,
)
from app.models.payslip_batch import PayslipBatch
from app.models.recruiting import PayoutStatusEnum, ReferralPayout
from app.models.rewards import RewardEvent
from app.models.tax import TaxRegimeElection
from app.models.user import User
from app.services import audit
from app.services.payroll.run import (
    CLOSED_STATUSES,
    _require_scope_covers,
    get_run,
    imported_from,
    is_imported,
    period_label,
)
from app.services.payroll.tds import financial_year_for

__all__ = ["RELEASED_SOURCE_TYPES", "unlock_blockers", "unlock_run"]

ZERO = Decimal(0)

#: The input sources approval marks paid (`inputs.PROVIDERS`), each of which an
#: unlock puts back. A test holds this equal to the providers' source types, so a
#: new source cannot be added without saying how an unlock undoes it.
RELEASED_SOURCE_TYPES = frozenset(
    {
        "bonus_computation",
        "arrear_batch",
        "encashment_request",
        "referral_payout",
        "reward_events",
        "advance_settlement",
        "loan_account",
        "loan_perquisite",  # never consumed: the provider adds nothing yet
        "esop_exercise",
        "payroll_adjustment",
        "overtime_entry",
        "shift_allowance",
    }
)

_RETURN_NAMES = {
    ReturnType.PF_ECR: "PF ECR",
    ReturnType.PF_ECR_ARREAR: "PF arrear ECR",
    ReturnType.ESIC: "ESIC",
    ReturnType.PROFESSIONAL_TAX: "Professional Tax",
    ReturnType.TDS_24Q: "TDS 24Q",
}
_BOOKS_NAMES = {"books_zoho": "Zoho Books", "books_finance": "the Finance books"}
_RUN_TYPE_NAMES = {
    PayrollRunType.REGULAR: "regular",
    PayrollRunType.OFF_CYCLE: "off-cycle",
    PayrollRunType.ARREAR: "arrear",
    PayrollRunType.BONUS: "bonus",
    PayrollRunType.FULL_AND_FINAL: "full and final",
}
_MAX_REASON = 1000


def _d(value: Any) -> Decimal:
    return Decimal(str(value)) if value is not None else ZERO


def _day(moment: datetime | date | None) -> str:
    return f"{moment:%d %b %Y}" if moment is not None else "an earlier date"


def _index(year: int, month: int) -> int:
    return year * 12 + month


def _reference(run: PayrollRun) -> str:
    # The same marker `inputs._reference` writes on a source this run consumed.
    return f"payroll_run:{run.id}"


async def _count(session: AsyncSession, user: User, model: type, *where: Any) -> int:
    return int(
        await session.scalar(
            tenant_scoped(select(func.count()).select_from(model).where(*where), model, user)
        )
        or 0
    )


async def _people_on_run(session: AsyncSession, user: User, run: PayrollRun) -> set[uuid.UUID]:
    rows = await session.scalars(
        tenant_scoped(
            select(Payslip.employee_id).where(Payslip.run_id == run.id), Payslip, user
        ).execution_options(hr_scope_bypass=True)
    )
    return set(rows.all())


# ── What stops an unlock ────────────────────────────────────────────────────


async def unlock_blockers(session: AsyncSession, user: User, run: PayrollRun) -> list[str]:
    """Why this run cannot be unlocked, in the words the screen shows. Empty: it can."""
    if is_imported(run):
        return [
            f"It was imported from {imported_from(run)} as paid, with the figures paid there. "
            "If it was imported in error, an admin can undo the import instead."
        ]
    if run.status is PayrollRunStatus.PAID:
        return [
            f"It was marked paid on {_day(run.payment_date or run.paid_at)}: the money has "
            "moved. A correction is an arrears or off-cycle run."
        ]
    if run.status is not PayrollRunStatus.APPROVED:
        return ["Only a locked run can be unlocked, and this one is not locked."]

    reasons: list[str] = []
    label = period_label(run.period_year, run.period_month)
    people = await _people_on_run(session, user, run)

    if run.published_at is not None:
        reasons.append(
            f"Its payslips were published to employees on {_day(run.published_at)}, so they "
            "have seen these figures."
        )
    reasons.extend(await _emailed(session, user, run, people))

    batches = (
        await session.scalars(
            tenant_scoped(
                select(DisbursementBatch.status).where(DisbursementBatch.payroll_run_id == run.id),
                DisbursementBatch,
                user,
            )
        )
    ).all()
    if batches:
        states = ", ".join(sorted({state.value.replace("_", " ") for state in batches}))
        reasons.append(
            f"A salary payment file was prepared from it ({len(batches)} batch(es): {states})."
        )

    postings = (
        await session.scalars(
            tenant_scoped(
                select(PayrollJournalPosting).where(PayrollJournalPosting.run_id == run.id),
                PayrollJournalPosting,
                user,
            )
        )
    ).all()
    for posting in postings:
        number = f" as {posting.external_number}" if posting.external_number else ""
        reasons.append(
            f"Its journal was posted to {_BOOKS_NAMES.get(posting.target, posting.target)}"
            f"{number} on {_day(posting.posted_at)}. Reverse it there and it still cannot be "
            "taken back here: the posting is the record that it happened."
        )

    reasons.extend(await _filed(session, user, run))

    mapped = int(
        await session.scalar(
            tenant_scoped(
                select(func.count(TdsChallanMapping.id))
                .join(Payslip, Payslip.id == TdsChallanMapping.payslip_id)
                .where(Payslip.run_id == run.id),
                TdsChallanMapping,
                user,
            ).execution_options(hr_scope_bypass=True)
        )
        or 0
    )
    if mapped:
        reasons.append(
            f"TDS deducted on {mapped} of its payslips is mapped to a deposited challan."
        )

    reasons.extend(await _runs_built_on_it(session, user, run))

    arrears = (
        await session.execute(
            tenant_scoped(
                select(ArrearBatch.from_period, ArrearBatch.to_period)
                .join(ArrearLine, ArrearLine.batch_id == ArrearBatch.id)
                .where(
                    ArrearLine.source_run_id == run.id,
                    ArrearBatch.status.in_(
                        [ArrearStatus.PENDING_APPROVAL, ArrearStatus.APPROVED, ArrearStatus.PAID]
                    ),
                )
                .distinct(),
                ArrearBatch,
                user,
            )
        )
    ).all()
    for from_period, to_period in arrears:
        reasons.append(
            f"Arrears for {from_period} to {to_period} were worked out against what this run "
            f"paid for {label}."
        )

    claims = (
        await _count(session, user, ReimbursementClaim, ReimbursementClaim.paid_in_run_id == run.id)
        + await _count(session, user, ExpenseClaim, ExpenseClaim.reimbursed_in_run_id == run.id)
        + await _count(session, user, LinkedClaimPayment, LinkedClaimPayment.run_id == run.id)
    )
    if claims:
        reasons.append(
            f"It paid {claims} claim(s) with salary, from before claims moved to reimbursement "
            "runs; their records (and Expense Genie, for its claims) show them paid by it."
        )
    if await _count(session, user, GratuityPayout, GratuityPayout.paid_in_run_id == run.id):
        reasons.append("It paid a gratuity, which its payout record shows as paid by this run.")

    reasons.extend(await _loans_moved_on(session, user, run))

    cancelled = (
        await session.scalars(
            tenant_scoped(
                select(PayrollAdjustment.name)
                .join(
                    PayrollAdjustmentApplication,
                    PayrollAdjustmentApplication.adjustment_id == PayrollAdjustment.id,
                )
                .where(
                    PayrollAdjustmentApplication.run_id == run.id,
                    PayrollAdjustment.status.in_(
                        [AdjustmentStatus.CANCELLED, AdjustmentStatus.REJECTED]
                    ),
                ),
                PayrollAdjustment,
                user,
            )
        )
    ).all()
    if cancelled:
        reasons.append(
            f"{len(cancelled)} adjustment(s) it paid were cancelled since "
            f"({', '.join(sorted(cancelled)[:5])}); a recompute would quietly drop them."
        )
    return reasons


async def _emailed(
    session: AsyncSession, user: User, run: PayrollRun, people: set[uuid.UUID]
) -> list[str]:
    """Payslips of this month emailed in a bulk batch since the run was locked."""
    if run.approved_at is None or not people:
        return []
    first = date(run.period_year, run.period_month, 1)
    batches = (
        await session.scalars(
            tenant_scoped(
                select(PayslipBatch).where(
                    PayslipBatch.action == "email",
                    PayslipBatch.period_start <= first,
                    PayslipBatch.period_end >= first,
                    PayslipBatch.created_at >= run.approved_at,
                ),
                PayslipBatch,
                user,
            )
        )
    ).all()
    on_run = {str(person) for person in people}
    sent: set[str] = set()
    sending = False
    for batch in batches:
        if batch.status in ("queued", "running") and on_run & {
            str(person) for person in batch.employee_ids or []
        }:
            sending = True
        sent |= {
            str(result.get("employee_id"))
            for result in batch.results or []
            if result.get("status") == "sent" and str(result.get("employee_id")) in on_run
        }
    reasons = []
    if sent:
        reasons.append(
            f"Payslips for this month were emailed to {len(sent)} of its employees in a bulk "
            "payslip email."
        )
    if sending:
        reasons.append("A bulk payslip email covering this month is being sent right now.")
    return reasons


async def _filed(session: AsyncSession, user: User, run: PayrollRun) -> list[str]:
    """Statutory returns for the period marked filed: the portal has these figures."""
    month = f"{run.period_year}-{run.period_month:02d}"
    # A 24Q is filed per quarter of the April-March year, as "2026-2027-Q3".
    _label, start, _end = financial_year_for(date(run.period_year, run.period_month, 1), 4)
    quarter = (run.period_month - 4) % 12 // 3 + 1
    quarters = [f"{start.year}-{start.year + 1}-Q{quarter}", f"{_label}-Q{quarter}"]
    records = (
        await session.scalars(
            tenant_scoped(
                select(FilingRecord).where(
                    FilingRecord.legal_entity_id == run.legal_entity_id,
                    FilingRecord.status == FilingStatus.FILED,
                    FilingRecord.period.in_([month, *quarters]),
                ),
                FilingRecord,
                user,
            )
        )
    ).all()
    reasons = []
    for record in records:
        if record.return_type is ReturnType.TDS_24Q and record.period == month:
            continue
        ack = (
            f" (acknowledgement {record.acknowledgement_number})"
            if record.acknowledgement_number
            else ""
        )
        reasons.append(
            f"The {_RETURN_NAMES.get(record.return_type, record.return_type.value)} return for "
            f"{record.period}{f' ({record.jurisdiction})' if record.jurisdiction else ''} was "
            f"filed on {_day(record.filed_at)}{ack}."
        )
    return reasons


async def _runs_built_on_it(session: AsyncSession, user: User, run: PayrollRun) -> list[str]:
    """Runs of the same company computed from this one's figures."""
    here = _index(run.period_year, run.period_month)
    others = (
        await session.scalars(
            tenant_scoped(
                select(PayrollRun).where(
                    PayrollRun.legal_entity_id == run.legal_entity_id,
                    PayrollRun.id != run.id,
                    PayrollRun.status != PayrollRunStatus.CANCELLED,
                    PayrollRun.period_year * 12 + PayrollRun.period_month >= here,
                ),
                PayrollRun,
                user,
            )
        )
    ).all()
    later_locked = sorted(
        (
            other
            for other in others
            if other.status in CLOSED_STATUSES
            and _index(other.period_year, other.period_month) > here
        ),
        key=lambda other: _index(other.period_year, other.period_month),
    )
    reasons = []
    if later_locked:
        later = later_locked[-1]
        reasons.append(
            f"{period_label(later.period_year, later.period_month)} payroll is locked too, and "
            "a later month's tax and year-to-date figures were worked from this one. Unlock the "
            "later month(s) first, latest first."
        )

    label = period_label(run.period_year, run.period_month)
    same_month = [
        other
        for other in others
        if (other.period_year, other.period_month) == (run.period_year, run.period_month)
    ]
    if run.run_type is PayrollRunType.REGULAR:
        on_top = [other for other in same_month if other.run_type is not PayrollRunType.REGULAR]
    else:
        # A supplementary run computed after this one was locked counted what it paid.
        on_top = [
            other
            for other in same_month
            if other.run_type is not PayrollRunType.REGULAR
            and (
                other.status not in CLOSED_STATUSES
                or (
                    other.approved_at is not None
                    and run.approved_at is not None
                    and other.approved_at > run.approved_at
                )
            )
        ]
    for other in on_top:
        kind = _RUN_TYPE_NAMES.get(other.run_type, other.run_type.value)
        if other.status in CLOSED_STATUSES:
            reasons.append(
                f"A locked {kind} run for {label} pays on top of this one. Unlock it first."
            )
        else:
            reasons.append(
                f"An open {kind} run for {label} pays on top of this one. Delete it first; "
                "open it again once this run is locked."
            )
    return reasons


async def _loans_moved_on(session: AsyncSession, user: User, run: PayrollRun) -> list[str]:
    """Loans this run recovered whose ledger has moved since."""
    mine = (
        await session.execute(
            tenant_scoped(
                select(LoanRepayment.loan_account_id, LoanRepayment.created_at).where(
                    LoanRepayment.payroll_run_id == run.id
                ),
                LoanRepayment,
                user,
            )
        )
    ).all()
    if not mine:
        return []
    when = {loan_id: created for loan_id, created in mine}
    later = (
        await session.execute(
            tenant_scoped(
                select(LoanRepayment.loan_account_id, LoanRepayment.created_at).where(
                    LoanRepayment.loan_account_id.in_(list(when)),
                    (LoanRepayment.payroll_run_id != run.id)
                    | LoanRepayment.payroll_run_id.is_(None),
                ),
                LoanRepayment,
                user,
            )
        )
    ).all()
    moved = {loan_id for loan_id, created in later if created > when[loan_id]}
    written_off = set(
        (
            await session.scalars(
                tenant_scoped(
                    select(LoanAccount.id).where(
                        LoanAccount.id.in_(list(when)),
                        LoanAccount.status == LoanStatus.WRITTEN_OFF,
                    ),
                    LoanAccount,
                    user,
                )
            )
        ).all()
    )
    reasons = []
    if moved:
        reasons.append(
            f"{len(moved)} loan(s) it recovered an instalment from have had a repayment "
            "recorded since (a prepayment, or a later month)."
        )
    if written_off:
        reasons.append(f"{len(written_off)} loan(s) it recovered from have been written off since.")
    return reasons


# ── Unlock ──────────────────────────────────────────────────────────────────


async def unlock_run(
    session: AsyncSession,
    user: User,
    run_id: uuid.UUID,
    *,
    reason: str,
    confirm: Confirm | None = None,
    request: Request | None = None,
) -> PayrollRun:
    """Take an approved run back to "computed, not locked", undoing what approval did."""
    run = await get_run(session, user, run_id, for_update=True)
    clean = (reason or "").strip()
    if not clean:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Say why this run is being unlocked. It goes on the run and in the audit log.",
        )
    if len(clean) > _MAX_REASON:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Keep the reason under {_MAX_REASON} characters.",
        )
    # It changes what everybody on the run is paid, so the unlocker's HR scope
    # covers all of them, as the approver's had to.
    _require_scope_covers(await _people_on_run(session, user, run), doing="unlock")
    # Approvals and unlocks of one month wait for each other, so a run of the
    # month cannot be approved on top of this one while it is being unlocked.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"payroll-approve:{run.tenant_id}:{run.period_year}-{run.period_month}"},
    )
    blockers = await unlock_blockers(session, user, run)
    if blockers:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"The {period_label(run.period_year, run.period_month)} run cannot be unlocked. "
                + " ".join(blockers)
            ),
        )
    if confirm is not None:
        await confirm()

    payslips = (
        await session.scalars(
            tenant_scoped(
                select(Payslip).where(Payslip.run_id == run.id), Payslip, user
            ).execution_options(hr_scope_bypass=True)
        )
    ).all()
    released = await _release_inputs(session, user, run, payslips)
    released["tax_regime_elections"] = await _release_elections(session, user, run, payslips)

    previous = {
        "approved_at": run.approved_at.isoformat() if run.approved_at else None,
        "approved_by_user_id": str(run.approved_by_user_id) if run.approved_by_user_id else None,
    }
    now = datetime.now(UTC)
    run.status = PayrollRunStatus.PENDING_REVIEW
    run.approved_at = None
    run.approved_by_user_id = None
    run.unlocked_at = now
    run.unlocked_by_user_id = user.id
    run.unlock_reason = clean
    run.unlock_count = (run.unlock_count or 0) + 1

    label = period_label(run.period_year, run.period_month)
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="payroll_run",
        entity_id=run.id,
        actor=user,
        changes={
            "step": "unlock",
            "from_status": PayrollRunStatus.APPROVED.value,
            "to_status": PayrollRunStatus.PENDING_REVIEW.value,
            "reason": clean,
            "previously": previous,
            "released": {key: count for key, count in released.items() if count},
            "total_net": str(run.total_net),
        },
        summary=f"Unlocked the {run.run_type.value} payroll run for {label}: {clean}",
        request=request,
    )
    await session.commit()
    await session.refresh(run)
    return run


async def _release_inputs(
    session: AsyncSession, user: User, run: PayrollRun, payslips: list[Payslip]
) -> dict[str, int]:
    """Put back everything approval marked paid by this run. The inverse of `consume_inputs`."""
    reference = _reference(run)
    released: dict[str, int] = defaultdict(int)

    # Loan instalments: off the ledger, and the loan as it was before them.
    lines = {
        str((line.get("source") or {}).get("id")): line
        for payslip in payslips
        for line in payslip.input_lines or []
        if (line.get("source") or {}).get("type") == "loan_account"
    }
    repayments = (
        await session.scalars(
            tenant_scoped(
                select(LoanRepayment).where(LoanRepayment.payroll_run_id == run.id),
                LoanRepayment,
                user,
            )
        )
    ).all()
    for repayment in repayments:
        loan = await session.scalar(
            tenant_scoped(
                select(LoanAccount)
                .where(LoanAccount.id == repayment.loan_account_id)
                .with_for_update(),
                LoanAccount,
                user,
            )
        )
        if loan is None:
            continue
        line = lines.get(str(loan.id))
        if line is None or line.get("requested") is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"The run cannot be unlocked: loan {loan.id} has an instalment from this run "
                    "but no line on its payslips to say what was due, so its balance cannot be "
                    "put back exactly."
                ),
            )
        # `requested` is the EMI plus what was carried forward into this month.
        loan.carried_forward = max(_d(line["requested"]) - _d(loan.emi_amount), ZERO)
        loan.outstanding_principal = _d(loan.outstanding_principal) + _d(
            repayment.principal_component
        )
        recovered_before = await _count(
            session,
            user,
            LoanRepayment,
            LoanRepayment.loan_account_id == loan.id,
            LoanRepayment.id != repayment.id,
            LoanRepayment.amount > 0,
        )
        # Approval made it ACTIVE on its first recovery and CLOSED on its last.
        if loan.status is LoanStatus.CLOSED or (
            loan.status is LoanStatus.ACTIVE and not recovered_before and _d(repayment.amount) > 0
        ):
            loan.status = LoanStatus.ACTIVE if recovered_before else LoanStatus.DISBURSED
            loan.closed_at = None
        released["loan_instalments"] += 1
    if repayments:
        # Bulk, not `session.delete`: the rows' loan relationship is lazy, and
        # async cannot load it to unhook them. Reached through tenant-scoped selects.
        await session.execute(
            delete(LoanRepayment).where(LoanRepayment.id.in_([r.id for r in repayments]))
        )

    # Adjustments: this month's payment comes off, and a one-time one is due again.
    applications = (
        await session.scalars(
            tenant_scoped(
                select(PayrollAdjustmentApplication).where(
                    PayrollAdjustmentApplication.run_id == run.id
                ),
                PayrollAdjustmentApplication,
                user,
            )
        )
    ).all()
    for application in applications:
        adjustment = await session.scalar(
            tenant_scoped(
                select(PayrollAdjustment)
                .where(PayrollAdjustment.id == application.adjustment_id)
                .with_for_update(),
                PayrollAdjustment,
                user,
            )
        )
        if adjustment is not None:
            adjustment.amount_applied = max(
                _d(adjustment.amount_applied) - _d(application.amount), ZERO
            )
            if adjustment.status is AdjustmentStatus.COMPLETED:
                adjustment.status = AdjustmentStatus.APPROVED
        released["adjustments"] += 1
    if applications:
        await session.execute(
            delete(PayrollAdjustmentApplication).where(
                PayrollAdjustmentApplication.id.in_([a.id for a in applications])
            )
        )

    # By the run's id, which `get_run` reached through the tenant scope.
    released["shift_allowances"] += len(
        (
            await session.execute(
                delete(ShiftAllowancePayment)
                .where(ShiftAllowancePayment.run_id == run.id)
                .returning(ShiftAllowancePayment.id)
            )
        ).all()
    )

    for entry in await _rows(session, user, OvertimeEntry, OvertimeEntry.paid_in_run_id == run.id):
        entry.paid_in_run_id = None
        if entry.status is OvertimeStatus.PAID:
            entry.status = OvertimeStatus.APPROVED
        released["overtime"] += 1

    for batch in await _rows(session, user, ArrearBatch, ArrearBatch.paid_in_run_id == run.id):
        batch.paid_in_run_id = None
        if batch.status is ArrearStatus.PAID:
            batch.status = ArrearStatus.APPROVED
        released["arrear_batches"] += 1

    # A bonus is scheduled into a run before it is paid by it: it stays scheduled.
    for bonus in await _rows(
        session,
        user,
        BonusComputation,
        BonusComputation.paid_in_run_id == run.id,
        BonusComputation.status == BonusStatus.PAID,
    ):
        bonus.status = BonusStatus.APPROVED
        bonus.paid_on = None
        released["statutory_bonus"] += 1

    for request_row in await _rows(
        session, user, EncashmentRequest, EncashmentRequest.paid_in_run_id == run.id
    ):
        request_row.paid_in_run_id = None
        if request_row.status is EncashmentStatus.PAID:
            request_row.status = EncashmentStatus.APPROVED
        released["leave_encashment"] += 1

    for payout in await _rows(
        session, user, ReferralPayout, ReferralPayout.payroll_reference == reference
    ):
        payout.payroll_reference = None
        payout.paid_at = None
        if payout.status is PayoutStatusEnum.PAID:
            payout.status = PayoutStatusEnum.SCHEDULED
        released["referral_bonuses"] += 1

    for event in await _rows(
        session, user, RewardEvent, RewardEvent.payroll_reference == reference
    ):
        event.payroll_reference = None
        released["reward_perquisites"] += 1

    for exercise in await _rows(
        session, user, EsopExercise, EsopExercise.payroll_reference == reference
    ):
        exercise.payroll_reference = None
        released["esop_perquisites"] += 1

    for settlement in await _rows(
        session, user, AdvanceSettlement, AdvanceSettlement.payroll_recovery_ref == reference
    ):
        settlement.payroll_recovery_ref = None
        released["advance_recoveries"] += 1

    return dict(released)


async def _rows(session: AsyncSession, user: User, model: type, *where: Any) -> list[Any]:
    return list(
        (
            await session.scalars(
                tenant_scoped(select(model).where(*where).with_for_update(), model, user)
            )
        ).all()
    )


async def _release_elections(
    session: AsyncSession, user: User, run: PayrollRun, payslips: list[Payslip]
) -> int:
    """Open again a regime election this approval locked, unless another locked run used it."""
    if run.approved_at is None:
        return 0
    years = {
        str((payslip.tds_working or {}).get("financial_year"))
        for payslip in payslips
        if (payslip.tds_working or {}).get("financial_year")
    }
    people = [payslip.employee_id for payslip in payslips]
    if not years or not people:
        return 0
    elections = (
        await session.scalars(
            tenant_scoped(
                select(TaxRegimeElection).where(
                    TaxRegimeElection.employee_id.in_(people),
                    TaxRegimeElection.financial_year.in_(years),
                    TaxRegimeElection.locked_at == run.approved_at,
                ),
                TaxRegimeElection,
                user,
            )
        )
    ).all()
    if not elections:
        return 0
    used = set(
        (
            await session.execute(
                tenant_scoped(
                    select(Payslip.employee_id, Payslip.tds_working["financial_year"].astext)
                    .join(PayrollRun, PayrollRun.id == Payslip.run_id)
                    .where(
                        Payslip.employee_id.in_([e.employee_id for e in elections]),
                        Payslip.run_id != run.id,
                        PayrollRun.status.in_(CLOSED_STATUSES),
                    ),
                    Payslip,
                    user,
                ).execution_options(hr_scope_bypass=True)
            )
        ).all()
    )
    opened = 0
    for election in elections:
        if (election.employee_id, election.financial_year) not in used:
            election.locked_at = None
            opened += 1
    return opened
