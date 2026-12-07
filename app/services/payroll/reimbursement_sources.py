"""What a reimbursement run pays: claims, never salary.

Four sources, each owned by another module. A reimbursement run reads them; it
does not re-decide any of them:

- **Salary reimbursements** — verified bills against a reimbursement component
  (fuel, phone, medical), paid exempt up to the year's entitlement.
- **Expense reimbursements** — approved expense claims, paid at cost.
- **Expense Genie claims** — approved there and unpaid, when the workspace pays
  them in AskMiraa (Payroll setup).
- **Travel advance balances** — a settled trip that cost more than its advance.

Until December 2026 these were lines on the payslip, paid in the payroll run.
They are not any more: the payroll run pays salary only, and these are paid in
their own run (`reimbursement_run.py`).

Two phases, as for payroll inputs:

- **collect**, read-only, repeated as often as the run is collected again;
- **consume**, at approval and in its transaction: each source marks its record
  paid by the run, after checking nothing else (another run, a leaver's full and
  final settlement) paid it first. If something did, approval refuses and asks
  for the run to be collected again rather than paying twice.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import tenant_filter, tenant_scoped
from app.models.employee import Employee
from app.models.expenses import (
    AdvanceSettlement,
    AdvanceStatusEnum,
    ExpenseClaim,
    ExpenseClaimStatusEnum,
    SettlementOutcomeEnum,
    TravelAdvance,
)
from app.models.linked_claims import LinkedClaimPayment
from app.models.loans import ClaimStatus, ReimbursementClaim, ReimbursementComponent
from app.models.reimbursement_run import ReimbursementRun, ReimbursementRunLine
from app.models.tenant import Tenant
from app.models.user import User
from app.services.loans import flexi
from app.services.loans.reimbursements import ReimbursementError, accepted_for_payment
from app.services.payroll import payroll_settings
from app.services.payroll.engine import InputKind, InputLine
from app.services.payroll.inputs import ProviderOutput, ProviderReport

__all__ = [
    "SOURCES",
    "SOURCE_TYPES",
    "AdvanceBalanceSource",
    "ClaimPaidElsewhereError",
    "ExpenseClaimSource",
    "ExpenseGenieClaimSource",
    "ReimbursementScope",
    "SalaryReimbursementSource",
    "advance_refund_line",
    "expense_claim_line",
    "run_reference",
]

ZERO = Decimal(0)


def _d(value: Any) -> Decimal:
    return Decimal(str(value)) if value is not None else ZERO


class ClaimPaidElsewhereError(Exception):
    """A claim on the run was paid or changed by something else after it was collected."""


@dataclass(frozen=True, slots=True)
class ReimbursementScope:
    """Who a reimbursement run pays, and the month it is for."""

    period_start: date
    period_end: date
    employee_ids: frozenset[uuid.UUID]


def run_reference(run: ReimbursementRun) -> str:
    """How a record that holds a free-text reference names the run that paid it."""
    return f"reimbursement_run:{run.id}"


def _conflict(what: str) -> ClaimPaidElsewhereError:
    return ClaimPaidElsewhereError(
        f"{what} was paid or changed by something else after this run was collected. "
        "Collect the run again so it pays what is actually still due."
    )


class ReimbursementSource:
    """One kind of claim. Subclasses implement `collect` and `consume`."""

    key: ClassVar[str]
    label: ClassVar[str]
    source_type: ClassVar[str]

    async def collect(
        self, session: AsyncSession, user: User, scope: ReimbursementScope
    ) -> ProviderOutput:  # pragma: no cover - interface
        raise NotImplementedError

    async def consume(
        self, session: AsyncSession, user: User, run: ReimbursementRun, line: ReimbursementRunLine
    ) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def report(self, output: ProviderOutput) -> ProviderReport:
        if output.not_asked is not None:
            return ProviderReport(
                key=self.key,
                label=self.label,
                status=output.not_asked[0],
                message=output.not_asked[1],
            )
        count = sum(len(v) for v in output.lines.values())
        report = ProviderReport(
            key=self.key,
            label=self.label,
            status="included" if count else "nothing_due",
            message=(
                f"{count} claim(s) on this run."
                if count
                else "Nothing is due from this source for this month."
            ),
            item_count=count,
        )
        if output.notices and not count:
            report.status, report.message = "blocked", output.notices[0]
        return report


# ── Salary reimbursements ───────────────────────────────────────────────────


class SalaryReimbursementSource(ReimbursementSource):
    """Verified reimbursement-component bills, paid exempt up to the entitlement.

    Salary reimbursements only. An expense claim is business expenditure, paid
    at cost by `ExpenseClaimSource` and never against an entitlement here.
    """

    key = "reimbursements"
    label = "Salary reimbursements"
    source_type = "reimbursement_claim"

    async def collect(
        self, session: AsyncSession, user: User, scope: ReimbursementScope
    ) -> ProviderOutput:
        output = ProviderOutput()
        if not scope.employee_ids:
            return output

        claims = (
            await session.scalars(
                tenant_scoped(
                    select(ReimbursementClaim)
                    .where(
                        ReimbursementClaim.employee_id.in_(scope.employee_ids),
                        ReimbursementClaim.status.in_([ClaimStatus.VERIFIED, ClaimStatus.PARTIAL]),
                        ReimbursementClaim.paid_in_run_id.is_(None),
                        ReimbursementClaim.paid_in_reimbursement_run_id.is_(None),
                        ReimbursementClaim.settled_in_settlement_id.is_(None),
                        ReimbursementClaim.accepted_amount > 0,
                    )
                    .order_by(ReimbursementClaim.created_at),
                    ReimbursementClaim,
                    user,
                )
            )
        ).all()
        if not claims:
            return output

        components = {
            row.code: row
            for row in (
                await session.scalars(
                    tenant_scoped(select(ReimbursementComponent), ReimbursementComponent, user)
                )
            ).all()
        }

        # What the year's entitlement has already paid, wherever it was paid.
        paid_rows = (
            await session.scalars(
                tenant_scoped(
                    select(ReimbursementClaim).where(
                        ReimbursementClaim.employee_id.in_({c.employee_id for c in claims}),
                        or_(
                            ReimbursementClaim.paid_in_run_id.is_not(None),
                            ReimbursementClaim.paid_in_reimbursement_run_id.is_not(None),
                            ReimbursementClaim.settled_in_settlement_id.is_not(None),
                        ),
                    ),
                    ReimbursementClaim,
                    user,
                )
            )
        ).all()
        used: dict[tuple[uuid.UUID, str, str], Decimal] = defaultdict(lambda: ZERO)
        for row in paid_rows:
            used[(row.employee_id, row.component_code, row.financial_year)] += _d(
                row.accepted_amount
            )

        for claim in claims:
            component = components.get(claim.component_code)
            if component is None:
                output.notices.append(
                    f"Reimbursement claim {claim.id} is for component "
                    f"'{claim.component_code}', which does not exist; it is not paid."
                )
                continue
            key = (claim.employee_id, claim.component_code, claim.financial_year)
            entitlement = await flexi.entitlement_for(
                session, user, claim.employee_id, claim.financial_year, component
            )
            remaining = max(ZERO, entitlement - used[key])
            try:
                payable, why = accepted_for_payment(
                    claim_amount=_d(claim.amount),
                    accepted_amount=_d(claim.accepted_amount),
                    remaining_entitlement=remaining,
                    status=claim.status.value,
                )
            except ReimbursementError as exc:
                output.notices.append(f"Reimbursement claim {claim.id}: {exc}")
                continue
            if payable <= ZERO:
                output.notices.append(f"Reimbursement claim {claim.id}: nothing is payable — {why}")
                continue
            used[key] += payable
            output.lines[claim.employee_id].append(
                InputLine(
                    provider=self.key,
                    code=f"REIMB_{claim.component_code}"[:32],
                    name=component.name,
                    kind=InputKind.REIMBURSEMENT,
                    amount=payable,
                    basis=why,
                    source={"type": self.source_type, "id": str(claim.id)},
                )
            )
        return output

    async def consume(
        self, session: AsyncSession, user: User, run: ReimbursementRun, line: ReimbursementRunLine
    ) -> None:
        claim = await session.scalar(
            tenant_scoped(
                select(ReimbursementClaim).where(
                    ReimbursementClaim.id == uuid.UUID(line.source_id)
                ),
                ReimbursementClaim,
                user,
            )
        )
        if (
            claim is None
            or claim.status not in (ClaimStatus.VERIFIED, ClaimStatus.PARTIAL)
            or claim.paid_in_run_id is not None
            or claim.settled_in_settlement_id is not None
            or claim.paid_in_reimbursement_run_id not in (None, run.id)
        ):
            raise _conflict("A salary reimbursement claim on this run")
        claim.paid_in_reimbursement_run_id = run.id


# ── Expense reimbursements ──────────────────────────────────────────────────


def expense_claim_line(
    *,
    claim_id: uuid.UUID,
    category_key: str,
    amount: Decimal,
    incurred_on: date,
    original_amount: Decimal | None = None,
    original_currency: str = "INR",
) -> InputLine:
    """One approved expense claim: paid at cost, never taxed.

    Business expenditure reimbursed at what it cost is not income, so the line
    carries no taxable amount — unlike a salary reimbursement component, which
    is exempt only against a bill and up to an entitlement.
    """
    if not isinstance(amount, Decimal):
        raise TypeError("An expense reimbursement must be a Decimal, not a float")
    label = category_key.replace("_", " ").strip().capitalize() or "Expense"
    spent = (
        f" ({original_currency} {original_amount} converted)"
        if original_amount is not None and original_currency.upper() != "INR"
        else ""
    )
    return InputLine(
        provider=ExpenseClaimSource.key,
        code="EXPENSE_REIMB",
        name=f"Expense reimbursement: {label}",
        kind=InputKind.REIMBURSEMENT,
        amount=amount,
        taxable_amount=ZERO,
        basis=(
            f"Approved {label.lower()} claim of {amount}{spent}, incurred "
            f"{incurred_on:%d %b %Y}. Business expenditure paid at cost; not taxable."
        ),
        source={"type": ExpenseClaimSource.source_type, "id": str(claim_id)},
    )


def advance_refund_line(
    *,
    settlement_id: uuid.UUID,
    refund_amount: Decimal,
    advance_amount: Decimal,
    claims_total: Decimal,
    settled_on: date,
) -> InputLine:
    """A trip that cost more than its advance: the balance owed to the employee."""
    if not isinstance(refund_amount, Decimal):
        raise TypeError("An advance refund must be a Decimal, not a float")
    return InputLine(
        provider=AdvanceBalanceSource.key,
        code="ADVANCE_REFUND",
        name="Travel advance: balance due to you",
        kind=InputKind.REIMBURSEMENT,
        amount=refund_amount,
        taxable_amount=ZERO,
        basis=(
            f"Approved trip claims of {claims_total} exceeded the {advance_amount} advance; "
            f"settled on {settled_on:%d %b %Y}. Not taxable."
        ),
        source={"type": AdvanceBalanceSource.source_type, "id": str(settlement_id)},
    )


class ExpenseClaimSource(ReimbursementSource):
    """Approved expense claims not yet paid, reimbursed at cost.

    A claim on a trip whose travel advance is still open waits: the advance
    already put money in the employee's hands for that trip, and settling it
    decides what is still owed (see `AdvanceBalanceSource`). Paying the claim
    here as well would pay the trip twice.
    """

    key = "expense_claims"
    label = "Expense reimbursements"
    source_type = "expense_claim"

    async def collect(
        self, session: AsyncSession, user: User, scope: ReimbursementScope
    ) -> ProviderOutput:
        output = ProviderOutput()
        if not scope.employee_ids:
            return output
        claims = (
            await session.scalars(
                tenant_scoped(
                    select(ExpenseClaim)
                    .where(
                        ExpenseClaim.employee_id.in_(scope.employee_ids),
                        ExpenseClaim.status == ExpenseClaimStatusEnum.APPROVED,
                        ExpenseClaim.reimbursed_in_run_id.is_(None),
                        ExpenseClaim.reimbursed_in_reimbursement_run_id.is_(None),
                        ExpenseClaim.advance_settlement_id.is_(None),
                        ExpenseClaim.settled_in_settlement_id.is_(None),
                        ExpenseClaim.amount > 0,
                    )
                    .order_by(ExpenseClaim.incurred_on, ExpenseClaim.created_at),
                    ExpenseClaim,
                    user,
                )
            )
        ).all()
        if not claims:
            return output

        trip_ids = {claim.travel_request_id for claim in claims if claim.travel_request_id}
        open_trips: set[uuid.UUID] = set()
        if trip_ids:
            open_trips = set(
                (
                    await session.scalars(
                        tenant_scoped(
                            select(TravelAdvance.travel_request_id).where(
                                TravelAdvance.travel_request_id.in_(trip_ids),
                                TravelAdvance.status == AdvanceStatusEnum.ISSUED,
                            ),
                            TravelAdvance,
                            user,
                        )
                    )
                ).all()
            )

        waiting = 0
        for claim in claims:
            if claim.travel_request_id in open_trips:
                waiting += 1
                continue
            output.lines[claim.employee_id].append(
                expense_claim_line(
                    claim_id=claim.id,
                    category_key=claim.category_key,
                    amount=_d(claim.amount),
                    incurred_on=claim.incurred_on,
                    original_amount=_d(claim.original_amount),
                    original_currency=claim.original_currency or "INR",
                )
            )
        if waiting:
            output.notices.append(
                f"{waiting} approved claim(s) are on trips whose travel advance is not settled "
                "yet. They are paid through the advance settlement, not directly, so the trip "
                "is not paid twice."
            )
        return output

    async def consume(
        self, session: AsyncSession, user: User, run: ReimbursementRun, line: ReimbursementRunLine
    ) -> None:
        claim = await session.scalar(
            tenant_scoped(
                select(ExpenseClaim).where(ExpenseClaim.id == uuid.UUID(line.source_id)),
                ExpenseClaim,
                user,
            )
        )
        if (
            claim is None
            or claim.status is not ExpenseClaimStatusEnum.APPROVED
            or claim.reimbursed_in_run_id is not None
            or claim.reimbursed_in_reimbursement_run_id not in (None, run.id)
            or claim.advance_settlement_id is not None
            or claim.settled_in_settlement_id is not None
        ):
            raise _conflict("An expense claim on this run")
        claim.status = ExpenseClaimStatusEnum.REIMBURSED
        claim.reimbursed_in_reimbursement_run_id = run.id
        claim.reimbursed_at = datetime.now(UTC)


# ── Expense Genie claims (with Expense Genie linked) ────────────────────────
#
# Approved, unpaid claims there are paid like AskMiraa's own claims; the approval
# records each one (LinkedClaimPayment) so no run pays it twice, and
# linked_expenses.hand_back tells Expense Genie.

GENIE = "expense"
GENIE_BRAND = "Expense Genie"
_GENIE_ZERO = Decimal("0.00")


def _rupees(value: Any) -> Decimal | None:
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount > 0 else None


async def _linked(session: AsyncSession, tenant_id: uuid.UUID) -> bool:
    tenant = await session.get(Tenant, tenant_id)
    return bool(tenant and (tenant.linked_products or {}).get(GENIE))


class ExpenseGenieClaimSource(ReimbursementSource):
    """Approved, unpaid Expense Genie claims of the people on this run."""

    key = "expense_genie_claims"
    label = f"{GENIE_BRAND} claims"
    source_type = "expense_genie_claim"

    async def collect(
        self, session: AsyncSession, user: User, scope: ReimbursementScope
    ) -> ProviderOutput:
        from app.services.products import data as products

        output = ProviderOutput()
        if not scope.employee_ids or not await _linked(session, user.tenant_id):
            return output
        if not await payroll_settings.pays_expense_genie_claims(session, user.tenant_id):
            output.not_asked = (
                "switched_off",
                f"Not paid in AskMiraa: switched off in Payroll setup. Finance pays approved "
                f"{GENIE_BRAND} claims there.",
            )
            return output
        try:
            answer = await products.ask(session, user, GENIE, "payable", {"scope": "company"})
        except products.ProductUnavailableError as exc:
            output.notices.append(
                f"{GENIE_BRAND} could not be asked for approved claims, so none are on "
                f"this run: {exc}"
            )
            return output

        people = (
            await session.execute(
                tenant_scoped(
                    select(Employee.id, Employee.work_email).where(
                        Employee.id.in_(scope.employee_ids)
                    ),
                    Employee,
                    user,
                )
            )
        ).all()
        by_email = {str(email).lower(): emp for emp, email in people if email}
        logins = (
            await session.execute(
                select(User.employee_id, User.email).where(
                    tenant_filter(User, user.tenant_id), User.employee_id.in_(scope.employee_ids)
                )
            )
        ).all()
        for emp, email in logins:
            if email:
                by_email.setdefault(str(email).lower(), emp)

        paid = set(
            (
                await session.scalars(
                    tenant_scoped(
                        select(LinkedClaimPayment.reference).where(
                            LinkedClaimPayment.product == GENIE
                        ),
                        LinkedClaimPayment,
                        user,
                    )
                )
            ).all()
        )
        foreign = 0
        for claim in answer.get("claims") or []:
            if not isinstance(claim, dict):
                continue
            reference = str(claim.get("reference") or "")[:128]
            employee_id = by_email.get(str(claim.get("submitter_email") or "").lower())
            amount = _rupees(claim.get("amount"))
            if not reference or reference in paid or employee_id is None or amount is None:
                continue
            if str(claim.get("currency") or "INR").upper() != "INR":
                foreign += 1
                continue
            category = str(claim.get("category") or "Expense").strip()[:60] or "Expense"
            title = str(claim.get("title") or "").strip()[:120]
            output.lines[employee_id].append(
                InputLine(
                    provider=self.key,
                    code="EXPENSE_GENIE",
                    name=f"Expense reimbursement: {category}",
                    kind=InputKind.REIMBURSEMENT,
                    amount=amount,
                    taxable_amount=_GENIE_ZERO,
                    basis=(
                        f"{GENIE_BRAND} claim {reference}"
                        + (f" ({title})" if title else "")
                        + f", approved there, of {amount}. Business expenditure paid at cost; "
                        "not taxable."
                    ),
                    source={
                        "type": self.source_type,
                        "id": reference,
                        "employee_id": str(employee_id),
                        "amount": str(amount),
                        "title": title,
                    },
                )
            )
        if foreign:
            output.notices.append(
                f"{foreign} approved {GENIE_BRAND} claim(s) are in another currency and are "
                "not paid here; settle them in Expense Genie."
            )
        return output

    async def consume(
        self, session: AsyncSession, user: User, run: ReimbursementRun, line: ReimbursementRunLine
    ) -> None:
        reference = line.source_id
        taken = await session.scalar(
            tenant_scoped(
                select(LinkedClaimPayment).where(
                    LinkedClaimPayment.product == GENIE,
                    LinkedClaimPayment.reference == reference,
                ),
                LinkedClaimPayment,
                user,
            )
        )
        if not reference or (taken is not None and taken.reimbursement_run_id != run.id):
            raise _conflict(f"The {GENIE_BRAND} claim {reference or '(unnamed)'}")
        if taken is not None:
            return
        source = line.source or {}
        session.add(
            LinkedClaimPayment(
                tenant_id=user.tenant_id,
                product=GENIE,
                reference=reference,
                employee_id=line.employee_id,
                reimbursement_run_id=run.id,
                amount=_d(line.amount),
                title=(str(source.get("title") or "") or None),
            )
        )


# ── Travel advance balances ─────────────────────────────────────────────────


class AdvanceBalanceSource(ReimbursementSource):
    """A settled trip that cost more than its advance: the balance, paid in the run.

    Consuming it also marks the trip's claims reimbursed: the advance paid the
    first part of them and this run pays the rest.
    """

    key = "advance_refunds"
    label = "Travel advance balances due"
    source_type = "advance_refund"

    async def collect(
        self, session: AsyncSession, user: User, scope: ReimbursementScope
    ) -> ProviderOutput:
        output = ProviderOutput()
        if not scope.employee_ids:
            return output
        rows = (
            await session.execute(
                tenant_scoped(
                    select(AdvanceSettlement, TravelAdvance)
                    .join(TravelAdvance, AdvanceSettlement.advance_id == TravelAdvance.id)
                    .where(
                        AdvanceSettlement.outcome == SettlementOutcomeEnum.REFUND_DUE_TO_EMPLOYEE,
                        AdvanceSettlement.refund_amount > 0,
                        AdvanceSettlement.payroll_refund_ref.is_(None),
                        AdvanceSettlement.settled_on <= scope.period_end,
                        TravelAdvance.employee_id.in_(scope.employee_ids),
                    ),
                    AdvanceSettlement,
                    user,
                )
            )
        ).all()
        for settlement, advance in rows:
            output.lines[advance.employee_id].append(
                advance_refund_line(
                    settlement_id=settlement.id,
                    refund_amount=_d(settlement.refund_amount),
                    advance_amount=_d(settlement.advance_amount),
                    claims_total=_d(settlement.claims_total),
                    settled_on=settlement.settled_on,
                )
            )
        return output

    async def consume(
        self, session: AsyncSession, user: User, run: ReimbursementRun, line: ReimbursementRunLine
    ) -> None:
        settlement = await session.scalar(
            tenant_scoped(
                select(AdvanceSettlement).where(AdvanceSettlement.id == uuid.UUID(line.source_id)),
                AdvanceSettlement,
                user,
            )
        )
        reference = run_reference(run)
        if settlement is None or settlement.payroll_refund_ref not in (None, reference):
            raise _conflict("A travel advance balance on this run")
        settlement.payroll_refund_ref = reference
        now = datetime.now(UTC)
        claims = (
            await session.scalars(
                tenant_scoped(
                    select(ExpenseClaim).where(
                        ExpenseClaim.advance_settlement_id == settlement.id,
                        ExpenseClaim.status == ExpenseClaimStatusEnum.APPROVED,
                    ),
                    ExpenseClaim,
                    user,
                )
            )
        ).all()
        for claim in claims:
            claim.status = ExpenseClaimStatusEnum.REIMBURSED
            claim.reimbursed_in_reimbursement_run_id = run.id
            claim.reimbursed_at = now


SOURCES: tuple[ReimbursementSource, ...] = (
    SalaryReimbursementSource(),
    ExpenseClaimSource(),
    ExpenseGenieClaimSource(),
    AdvanceBalanceSource(),
)

#: Every source by the record type its lines pay.
BY_SOURCE_TYPE: dict[str, ReimbursementSource] = {s.source_type: s for s in SOURCES}
#: The record types a reimbursement run pays, and a payroll run no longer does.
SOURCE_TYPES: frozenset[str] = frozenset(BY_SOURCE_TYPE)
