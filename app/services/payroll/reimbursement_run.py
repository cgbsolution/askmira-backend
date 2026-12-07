"""Reimbursement runs: the month's claims, paid apart from salary.

The payroll run pays salary only. Claims — verified salary-reimbursement bills,
approved expense claims, Expense Genie claims, travel advance balances — are
paid here, in a run of their own per company and month
(`models/reimbursement_run.py` has the lifecycle).

- **Create** opens a draft for a company and month. One open run per company
  and month; once it is locked another can be opened for claims approved since.
- **Collect** reads what is due from every source (`reimbursement_sources`) for
  the people in the company on the month's last day, and replaces the run's
  lines. Repeatable until approval; it never marks anything paid.
- **Approve & lock** is maker-checker (not whoever collected it), needs fresh
  proof of identity, and marks every claim paid by this run in the same
  transaction as its audit row. A claim something else paid in the meantime
  refuses the approval: collect again.
- **Mark paid** records that the money moved, with the payment date.
- **Delete** removes a run that is not locked, with its lines.
"""

from __future__ import annotations

import calendar
import io
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, Request, status
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import hr_scope
from app.core.deps import tenant_scoped
from app.core.step_up import Confirm
from app.models.audit import AuditAction
from app.models.employee import Employee
from app.models.org import LegalEntity
from app.models.reimbursement_run import (
    OPEN_REIMBURSEMENT_STATUSES,
    ReimbursementRun,
    ReimbursementRunLine,
    ReimbursementRunStatus,
)
from app.models.user import User
from app.services import audit
from app.services.attendance import service as attendance_service
from app.services.payroll import companies
from app.services.payroll.reimbursement_sources import (
    BY_SOURCE_TYPE,
    SOURCES,
    ClaimPaidElsewhereError,
    ReimbursementScope,
)

__all__ = [
    "RunView",
    "approve_run",
    "collect_run",
    "create_run",
    "delete_run",
    "get_run",
    "list_runs",
    "mark_paid",
    "run_detail",
    "run_views",
    "run_xlsx",
]

_ZERO = Decimal(0)
_RUPEE = Decimal("0.01")
_LABELS = {source.key: source.label for source in SOURCES}


def period_bounds(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def period_label(year: int, month: int) -> str:
    return f"{calendar.month_name[month]} {year}"


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Reimbursement run not found"
    )


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


async def get_run(
    session: AsyncSession, user: User, run_id: uuid.UUID, *, for_update: bool = False
) -> ReimbursementRun:
    """The run, tenant-scoped.

    `for_update` locks its row until the transaction ends, and reads it fresh:
    every step that changes a run takes it, so two of them on one run (a
    double click on Approve, a Collect while somebody approves) run one after
    the other and the second sees what the first did.
    """
    stmt = tenant_scoped(
        select(ReimbursementRun).where(ReimbursementRun.id == run_id), ReimbursementRun, user
    )
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    run = await session.scalar(stmt)
    if run is None:
        raise _not_found()
    return run


def _require_scope_covers(people: set[uuid.UUID], *, doing: str) -> None:
    """Refuse when the caller's department/location scope leaves out somebody on the run."""
    scope = hr_scope.current_scope()
    if scope is None:
        return
    outside = people - set(scope.employee_ids)
    if outside:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"This run pays {len(outside)} people outside your department or location "
                f"scope, so you cannot {doing} it. A reimbursement run is collected and "
                "signed off by somebody whose scope covers everybody on it."
            ),
        )


# ── Reads ───────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class RunView:
    """A run with the names its screen shows."""

    run: ReimbursementRun
    legal_entity_name: str | None = None
    names: dict[uuid.UUID, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        run = self.run
        return {
            "id": run.id,
            "legal_entity_id": run.legal_entity_id,
            "legal_entity_name": self.legal_entity_name,
            "period_year": run.period_year,
            "period_month": run.period_month,
            "status": run.status,
            "payment_date": run.payment_date,
            "employee_count": run.employee_count,
            "item_count": run.item_count,
            "total_amount": Decimal(str(run.total_amount)).quantize(_RUPEE),
            "sources": list(run.source_reports or []),
            "notices": list(run.notices or []),
            "created_at": run.created_at,
            "created_by_name": self.names.get(run.created_by_user_id)
            if run.created_by_user_id
            else None,
            "collected_at": run.collected_at,
            "collected_by_user_id": run.collected_by_user_id,
            "collected_by_name": self.names.get(run.collected_by_user_id)
            if run.collected_by_user_id
            else None,
            "approved_at": run.approved_at,
            "approved_by_name": self.names.get(run.approved_by_user_id)
            if run.approved_by_user_id
            else None,
            "paid_at": run.paid_at,
            "paid_by_name": self.names.get(run.paid_by_user_id) if run.paid_by_user_id else None,
        }


async def run_views(
    session: AsyncSession, user: User, runs: list[ReimbursementRun]
) -> list[RunView]:
    entity_ids = {run.legal_entity_id for run in runs}
    entities: dict[uuid.UUID, str] = {}
    if entity_ids:
        entities = {
            row.id: row.name
            for row in (
                await session.execute(
                    tenant_scoped(
                        select(LegalEntity.id, LegalEntity.name).where(
                            LegalEntity.id.in_(entity_ids)
                        ),
                        LegalEntity,
                        user,
                    )
                )
            ).all()
        }
    user_ids = {
        value
        for run in runs
        for value in (
            run.created_by_user_id,
            run.collected_by_user_id,
            run.approved_by_user_id,
            run.paid_by_user_id,
        )
        if value is not None
    }
    names: dict[uuid.UUID, str] = {}
    if user_ids:
        names = {
            row.id: row.full_name
            for row in (
                await session.execute(
                    tenant_scoped(
                        select(User.id, User.full_name).where(User.id.in_(user_ids)), User, user
                    )
                )
            ).all()
        }
    return [RunView(run, entities.get(run.legal_entity_id), names) for run in runs]


async def list_runs(
    session: AsyncSession,
    user: User,
    *,
    year: int | None = None,
    run_status: ReimbursementRunStatus | None = None,
    page: int = 1,
    page_size: int = 25,
) -> tuple[list[ReimbursementRun], int]:
    """Runs newest month first."""
    stmt = tenant_scoped(select(ReimbursementRun), ReimbursementRun, user)
    count_stmt = tenant_scoped(select(func.count(ReimbursementRun.id)), ReimbursementRun, user)
    if year:
        stmt = stmt.where(ReimbursementRun.period_year == year)
        count_stmt = count_stmt.where(ReimbursementRun.period_year == year)
    if run_status is not None:
        stmt = stmt.where(ReimbursementRun.status == run_status.value)
        count_stmt = count_stmt.where(ReimbursementRun.status == run_status.value)
    total = int(await session.scalar(count_stmt) or 0)
    rows = (
        await session.scalars(
            stmt.order_by(
                ReimbursementRun.period_year.desc(),
                ReimbursementRun.period_month.desc(),
                ReimbursementRun.created_at.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return list(rows), total


async def _lines(
    session: AsyncSession, user: User, run: ReimbursementRun
) -> list[tuple[ReimbursementRunLine, Employee]]:
    return list(
        (
            await session.execute(
                tenant_scoped(
                    select(ReimbursementRunLine, Employee)
                    .join(Employee, ReimbursementRunLine.employee_id == Employee.id)
                    .where(ReimbursementRunLine.run_id == run.id)
                    .order_by(Employee.employee_code, ReimbursementRunLine.created_at),
                    ReimbursementRunLine,
                    user,
                )
            )
        ).all()
    )


async def run_detail(session: AsyncSession, user: User, run_id: uuid.UUID) -> dict[str, Any]:
    """The run, everybody on it with their total and salary account, and every claim."""
    from app.services.payroll.register_xlsx import _salary_accounts

    run = await get_run(session, user, run_id)
    (view,) = await run_views(session, user, [run])
    rows = await _lines(session, user, run)
    employees: dict[uuid.UUID, Employee] = {}
    totals: dict[uuid.UUID, Decimal] = defaultdict(lambda: _ZERO)
    counts: dict[uuid.UUID, int] = defaultdict(int)
    for line, employee in rows:
        employees[employee.id] = employee
        totals[employee.id] += Decimal(str(line.amount))
        counts[employee.id] += 1
    accounts = await _salary_accounts(session, user, list(employees.values()))
    return {
        "run": view.as_dict(),
        "employees": [
            {
                "employee_id": employee.id,
                "employee_code": employee.employee_code,
                "employee_name": employee.full_name,
                "item_count": counts[employee.id],
                "total": totals[employee.id].quantize(_RUPEE),
                "bank_name": accounts.get(employee.id, (None, None, None))[0],
                "bank_account": accounts.get(employee.id, (None, None, None))[1],
                "bank_ifsc": accounts.get(employee.id, (None, None, None))[2],
            }
            for employee in employees.values()
        ],
        "lines": [
            {
                "id": line.id,
                "employee_id": employee.id,
                "employee_code": employee.employee_code,
                "employee_name": employee.full_name,
                "provider": line.provider,
                "source_label": _LABELS.get(line.provider, line.provider),
                "code": line.code,
                "name": line.name,
                "amount": Decimal(str(line.amount)).quantize(_RUPEE),
                "basis": line.basis,
                "source_type": line.source_type,
                "source_id": line.source_id,
            }
            for line, employee in rows
        ],
    }


# ── Create ──────────────────────────────────────────────────────────────────


async def create_run(
    session: AsyncSession,
    user: User,
    *,
    legal_entity_id: uuid.UUID,
    period_year: int,
    period_month: int,
    request: Request | None = None,
) -> ReimbursementRun:
    """Open a draft reimbursement run for a company and month."""
    entity = await session.scalar(
        tenant_scoped(
            select(LegalEntity).where(LegalEntity.id == legal_entity_id), LegalEntity, user
        )
    )
    if entity is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    if not 1 <= period_month <= 12:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Choose a month from 1 to 12."
        )
    start, _ = period_bounds(period_year, period_month)
    today = await attendance_service.local_today(session, user)
    if start > today:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"{period_label(period_year, period_month)} has not started yet. A "
                "reimbursement run is opened for this month or an earlier one."
            ),
        )
    label = period_label(period_year, period_month)
    existing = await session.scalar(
        tenant_scoped(
            select(ReimbursementRun.id).where(
                ReimbursementRun.legal_entity_id == legal_entity_id,
                ReimbursementRun.period_year == period_year,
                ReimbursementRun.period_month == period_month,
                ReimbursementRun.status.in_(OPEN_REIMBURSEMENT_STATUSES),
            ),
            ReimbursementRun,
            user,
        )
    )
    if existing is not None:
        raise _conflict(
            f"A reimbursement run for {entity.name}, {label} is already open (not locked). "
            "Open it and collect it again, or delete it."
        )

    run = ReimbursementRun(
        tenant_id=user.tenant_id,
        legal_entity_id=legal_entity_id,
        period_year=period_year,
        period_month=period_month,
        status=ReimbursementRunStatus.DRAFT.value,
        created_by_user_id=user.id,
    )
    session.add(run)
    # Read before the flush: a rollback expires every loaded row, and reading
    # one afterwards would fail instead of answering.
    entity_name = entity.name
    try:
        await session.flush()
    except IntegrityError as exc:
        # Two people (or one double click) opening the same month at the same moment.
        await session.rollback()
        raise _conflict(
            f"A reimbursement run for {entity_name}, {label} was opened just now. "
            "Refresh the list and open it."
        ) from exc
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="reimbursement_run",
        entity_id=run.id,
        actor=user,
        changes={"period": f"{period_month}/{period_year}", "legal_entity": entity_name},
        summary=f"Opened the reimbursement run for {entity_name}, {label}",
        request=request,
    )
    await session.commit()
    await session.refresh(run)
    return run


# ── Collect ─────────────────────────────────────────────────────────────────


async def _people(session: AsyncSession, user: User, run: ReimbursementRun, end: date) -> set:
    """Everybody in the company on the month's last day, joined or left, not deleted."""
    in_company = await companies.members_on(session, user, run.legal_entity_id, end)
    if hr_scope.current_scope() is not None:
        whole = await companies.members_on(
            session, user, run.legal_entity_id, end, whole_workspace=True
        )
        everyone = await session.scalars(
            tenant_scoped(
                select(Employee.id).where(Employee.id.in_(whole), Employee.deleted_at.is_(None)),
                Employee,
                user,
            ).execution_options(hr_scope_bypass=True)
        )
        _require_scope_covers(set(everyone.all()), doing="collect")
    if not in_company:
        return set()
    return set(
        (
            await session.scalars(
                tenant_scoped(
                    select(Employee.id).where(
                        Employee.id.in_(in_company), Employee.deleted_at.is_(None)
                    ),
                    Employee,
                    user,
                )
            )
        ).all()
    )


async def collect_run(
    session: AsyncSession, user: User, run_id: uuid.UUID, *, request: Request | None = None
) -> ReimbursementRun:
    """Read what is due from every source and replace the run's lines. Marks nothing paid."""
    run = await get_run(session, user, run_id, for_update=True)
    label = period_label(run.period_year, run.period_month)
    if not run.is_open:
        raise _conflict(
            f"The {label} reimbursement run is locked ({run.status.replace('_', ' ')}). "
            "Claims approved since are paid in a new run."
        )
    start, end = period_bounds(run.period_year, run.period_month)
    people = await _people(session, user, run, end)
    scope = ReimbursementScope(period_start=start, period_end=end, employee_ids=frozenset(people))

    reports: list[dict[str, Any]] = []
    notices: list[dict[str, str]] = []
    new_lines: list[ReimbursementRunLine] = []
    for source in SOURCES:
        output = await source.collect(session, user, scope)
        reports.append(source.report(output).as_dict())
        notices.extend(
            {"key": source.key, "label": source.label, "message": notice}
            for notice in output.notices
        )
        for employee_id, items in output.lines.items():
            for item in items:
                if item.amount <= 0:
                    continue
                new_lines.append(
                    ReimbursementRunLine(
                        tenant_id=user.tenant_id,
                        run_id=run.id,
                        employee_id=employee_id,
                        provider=item.provider,
                        code=item.code[:32],
                        name=item.name[:255],
                        amount=item.amount.quantize(_RUPEE),
                        basis=item.basis,
                        source_type=str(item.source.get("type") or source.source_type),
                        source_id=str(item.source.get("id") or "")[:128],
                        source=dict(item.source),
                    )
                )

    await session.execute(
        delete(ReimbursementRunLine).where(
            ReimbursementRunLine.run_id == run.id,
            ReimbursementRunLine.tenant_id == user.tenant_id,
        )
    )
    session.add_all(new_lines)

    total = sum((line.amount for line in new_lines), _ZERO)
    run.item_count = len(new_lines)
    run.employee_count = len({line.employee_id for line in new_lines})
    run.total_amount = total
    run.source_reports = reports
    run.notices = notices
    run.collected_at = datetime.now(UTC)
    run.collected_by_user_id = user.id
    run.status = (
        ReimbursementRunStatus.PENDING_REVIEW.value
        if new_lines
        else ReimbursementRunStatus.DRAFT.value
    )

    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="reimbursement_run",
        entity_id=run.id,
        actor=user,
        changes={
            "step": "collect",
            "claims": len(new_lines),
            "employees": run.employee_count,
            "total_amount": str(total),
        },
        summary=f"Collected {len(new_lines)} claim(s) for the {label} reimbursement run",
        request=request,
    )
    await session.commit()
    await session.refresh(run)
    return run


# ── Approve & lock ──────────────────────────────────────────────────────────


async def approve_run(
    session: AsyncSession,
    user: User,
    run_id: uuid.UUID,
    *,
    confirm: Confirm | None = None,
    request: Request | None = None,
) -> ReimbursementRun:
    """Sign off a collected run and mark every claim on it paid by it.

    Whoever collected the run cannot approve it.
    """
    run = await get_run(session, user, run_id, for_update=True)
    label = period_label(run.period_year, run.period_month)
    if run.status != ReimbursementRunStatus.PENDING_REVIEW.value:
        if run.status == ReimbursementRunStatus.DRAFT.value:
            raise _conflict(
                f"The {label} reimbursement run has no claims to approve. Collect it first; "
                "if nothing is due, delete it."
            )
        raise _conflict(f"The {label} reimbursement run is already locked.")
    if run.collected_by_user_id is not None and run.collected_by_user_id == user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "You collected this run, so somebody else has to approve it. Reimbursements "
                "are maker-checker, like payroll: the person who prepares the numbers does "
                "not sign them off."
            ),
        )
    rows = list(
        (
            await session.scalars(
                tenant_scoped(
                    select(ReimbursementRunLine).where(ReimbursementRunLine.run_id == run.id),
                    ReimbursementRunLine,
                    user,
                ).execution_options(hr_scope_bypass=True)
            )
        ).all()
    )
    if hr_scope.current_scope() is not None:
        _require_scope_covers({line.employee_id for line in rows}, doing="approve")
    if confirm is not None:
        await confirm()

    # Two runs that hold the same claim (two months of one company, or two
    # companies after a move) approve one after the other.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"reimbursement-approve:{run.tenant_id}"},
    )
    run_id_value, total = run.id, str(run.total_amount)
    try:
        for line in rows:
            source = BY_SOURCE_TYPE.get(line.source_type)
            if source is None:
                raise ClaimPaidElsewhereError(
                    f"The line '{line.name}' names a source this system does not recognise. "
                    "Collect the run again."
                )
            await source.consume(session, user, run, line)
    except ClaimPaidElsewhereError as exc:
        await session.rollback()
        raise _conflict(str(exc)) from exc

    now = datetime.now(UTC)
    run.status = ReimbursementRunStatus.APPROVED.value
    run.approved_at = now
    run.approved_by_user_id = user.id
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.APPROVE,
        entity_type="reimbursement_run",
        entity_id=run_id_value,
        actor=user,
        changes={"step": "approve", "claims_paid": len(rows), "total_amount": total},
        summary=f"Approved and locked the {label} reimbursement run",
        request=request,
    )
    await session.commit()
    await session.refresh(run)

    # Expense Genie claims this run paid: recorded as paid there too (retried if it is down).
    from app.services.payroll import linked_expenses

    await linked_expenses.hand_back(session, user, run)
    await session.refresh(run)
    return run


# ── Pay, delete ─────────────────────────────────────────────────────────────


async def mark_paid(
    session: AsyncSession,
    user: User,
    run_id: uuid.UUID,
    *,
    payment_date: date | None = None,
    request: Request | None = None,
) -> ReimbursementRun:
    """Record that the money moved. A paid run is history."""
    run = await get_run(session, user, run_id, for_update=True)
    label = period_label(run.period_year, run.period_month)
    if run.status != ReimbursementRunStatus.APPROVED.value:
        raise _conflict(
            f"Only an approved reimbursement run can be marked paid; the {label} run is "
            f"{run.status.replace('_', ' ')}."
        )
    today = await attendance_service.local_today(session, user)
    if payment_date is not None:
        start, _ = period_bounds(run.period_year, run.period_month)
        if payment_date < start:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"The payment date {payment_date:%d %b %Y} is before {label}.",
            )
        if payment_date > today:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"The payment date {payment_date:%d %b %Y} is in the future. Mark the run "
                    "paid once the money has gone."
                ),
            )
        run.payment_date = payment_date
    else:
        run.payment_date = today
    run.status = ReimbursementRunStatus.PAID.value
    run.paid_at = datetime.now(UTC)
    run.paid_by_user_id = user.id
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.UPDATE,
        entity_type="reimbursement_run",
        entity_id=run.id,
        actor=user,
        changes={
            "step": "paid",
            "payment_date": run.payment_date.isoformat(),
            "total_amount": str(run.total_amount),
        },
        summary=f"Marked the {label} reimbursement run paid",
        request=request,
    )
    await session.commit()
    await session.refresh(run)
    return run


async def delete_run(
    session: AsyncSession, user: User, run_id: uuid.UUID, *, request: Request | None = None
) -> None:
    """Remove a run that is not locked, with its lines. Nothing on it was marked paid."""
    run = await get_run(session, user, run_id, for_update=True)
    label = period_label(run.period_year, run.period_month)
    if not run.is_open:
        raise _conflict(
            f"The {label} reimbursement run is locked ({run.status}) and cannot be deleted: "
            "its claims are recorded as paid by it."
        )
    snapshot = {
        "period": f"{run.period_month}/{run.period_year}",
        "legal_entity_id": str(run.legal_entity_id),
        "status": run.status,
        "claims_removed": run.item_count,
        "total_amount": str(run.total_amount),
    }
    deleted_id = run.id
    await session.execute(
        delete(ReimbursementRunLine).where(
            ReimbursementRunLine.run_id == deleted_id,
            ReimbursementRunLine.tenant_id == user.tenant_id,
        )
    )
    await session.execute(
        delete(ReimbursementRun).where(
            ReimbursementRun.id == deleted_id, ReimbursementRun.tenant_id == user.tenant_id
        )
    )
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.DELETE,
        entity_type="reimbursement_run",
        entity_id=deleted_id,
        actor=user,
        changes=snapshot,
        summary=f"Deleted the {label} reimbursement run",
        request=request,
    )
    await session.commit()


# ── Excel ───────────────────────────────────────────────────────────────────

_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="7D0712")  # AskMiraa maroon
_TOTAL_FILL = PatternFill("solid", fgColor="F3ECE6")  # Cream
_THIN = Side(style="thin", color="D9CFC7")
_BOX = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_MONEY = "#,##0.00"


def _sheet(sheet, title: str, subtitle: list[str], headings: list[str], rows: list[list]) -> None:
    sheet["A1"] = title
    sheet["A1"].font = Font(bold=True, size=14, color="1F1B16")
    for offset, line in enumerate(subtitle, start=2):
        sheet.cell(row=offset, column=1, value=line).font = Font(italic=True, color="6B6259")
    head = len(subtitle) + 3
    for index, heading in enumerate(headings, start=1):
        cell = sheet.cell(row=head, column=index, value=heading)
        cell.font, cell.fill, cell.border = _HEADER_FONT, _HEADER_FILL, _BOX
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for r, values in enumerate(rows, start=head + 1):
        for c, value in enumerate(values, start=1):
            cell = sheet.cell(row=r, column=c, value=value)
            cell.border = _BOX
            if isinstance(value, Decimal):
                cell.number_format = _MONEY
            elif isinstance(value, str):
                # Codes, account numbers and IFSCs stay text: never "1.2E+11".
                cell.number_format = "@"
    for index, heading in enumerate(headings, start=1):
        width = max([len(heading)] + [len(str(row[index - 1] or "")) for row in rows[:500]])
        sheet.column_dimensions[get_column_letter(index)].width = min(max(width + 2, 10), 60)
    sheet.freeze_panes = sheet.cell(row=head + 1, column=1)


async def run_xlsx(
    session: AsyncSession, user: User, run_id: uuid.UUID, request: Request | None = None
) -> tuple[str, bytes]:
    """The run as Excel: who is paid what and where (sheet 1), and every claim (sheet 2)."""
    detail = await run_detail(session, user, run_id)
    run = detail["run"]
    label = period_label(run["period_year"], run["period_month"])
    if not detail["lines"]:
        raise _conflict(f"The {label} reimbursement run has no claims yet. Collect it first.")
    state = {
        "draft": "Not locked",
        "pending_review": "Not locked: can still change until it is approved",
        "approved": "Locked: approved",
        "paid": "Locked: paid",
    }[run["status"]]
    if run["status"] == "paid" and run["payment_date"]:
        state += f" on {run['payment_date']:%d %b %Y}"
    subtitle = [
        f"{run['legal_entity_name'] or ''} · {state}",
        f"Paid apart from salary: these amounts are not in the {label} payroll run.",
        f"Downloaded {datetime.now(UTC):%d %b %Y %H:%M} UTC by {user.full_name}.",
    ]

    book = Workbook()
    summary = book.active
    summary.title = "Reimbursements"
    people = detail["employees"]
    total = sum((p["total"] for p in people), _ZERO)
    rows: list[list] = [
        [
            index,
            p["employee_code"],
            p["employee_name"],
            p["item_count"],
            p["total"],
            p["bank_name"],
            p["bank_account"],
            p["bank_ifsc"],
        ]
        for index, p in enumerate(people, start=1)
    ]
    rows.append(["", "", "Total", sum(p["item_count"] for p in people), total, "", "", ""])
    _sheet(
        summary,
        f"Reimbursement run — {label}",
        subtitle,
        [
            "S.No",
            "Employee code",
            "Employee name",
            "Claims",
            "Amount",
            "Bank name",
            "Bank account",
            "IFSC",
        ],
        rows,
    )
    last = summary.max_row
    for column in range(1, 9):
        cell = summary.cell(row=last, column=column)
        cell.font, cell.fill = Font(bold=True), _TOTAL_FILL

    claims = book.create_sheet("Claims")
    _sheet(
        claims,
        f"Claims on the {label} reimbursement run",
        subtitle[:1],
        ["Employee code", "Employee name", "Source", "Claim", "Amount", "Why this amount"],
        [
            [
                line["employee_code"],
                line["employee_name"],
                line["source_label"],
                line["name"],
                line["amount"],
                line["basis"],
            ]
            for line in detail["lines"]
        ],
    )

    buffer = io.BytesIO()
    book.save(buffer)
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.EXPORT,
        entity_type="reimbursement_run",
        entity_id=run["id"],
        actor=user,
        changes={"format": "xlsx", "employees": len(people), "claims": len(detail["lines"])},
        summary=f"Downloaded the {label} reimbursement run",
        request=request,
    )
    await session.commit()
    filename = f"reimbursements-{run['period_year']}-{run['period_month']:02d}.xlsx"
    return filename, buffer.getvalue()
