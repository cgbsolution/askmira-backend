"""Payroll runs and statutory rule sets (FRD 5.2).

HR-gated at the router. Thin: parse, gate, delegate to
`app.services.payroll.run` / `payslips` / `rule_sets`, serialise.

Employees read their own payslips through `payslips.py`, which is not
HR-gated and is declared in `app/core/access_policies/payroll_run.py`.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.core.deps import CurrentUser, DbSession, require_roles
from app.core.step_up import confirmation
from app.models.payroll import PayrollRunStatus
from app.models.user import UserRole
from app.schemas.challan_files import ChallanOptions, ChallanPreview, ChallanRequest
from app.schemas.common import Page
from app.schemas.payroll_inputs import LedgerMappingRead, LedgerMappingSave
from app.schemas.payroll_run import (
    InputSourceOptionRead,
    PayrollRunCreate,
    PayrollRunRead,
    PayrollSettingsRead,
    PayrollSettingsUpdate,
    PayslipRead,
    RegisterRead,
    RuleSetApprove,
    RuleSetCreate,
    RuleSetRead,
    RuleStandardRead,
    RunCancel,
    RunMarkPaid,
    RunOrigin,
    RunUnlock,
    VarianceAcknowledge,
    VarianceBulkAcknowledge,
)
from app.services.connections import zoho_books
from app.services.payroll import challan_files as challan_service
from app.services.payroll import journal as journal_service
from app.services.payroll import payroll_settings
from app.services.payroll import payslips as payslip_service
from app.services.payroll import register_xlsx as register_xlsx_service
from app.services.payroll import rule_sets as rule_set_service
from app.services.payroll import run as run_service
from app.services.payroll import unlock as unlock_service
from app.services.payroll.inputs import PROVIDER_KEYS

PAYROLL_ROLES = (UserRole.ADMIN, UserRole.SUB_ADMIN)
ADMIN_ROLES = (UserRole.ADMIN,)

router = APIRouter(
    prefix="/payroll",
    tags=["payroll"],
    dependencies=[Depends(require_roles(*PAYROLL_ROLES))],
)

ADMIN_ONLY = [Depends(require_roles(*ADMIN_ROLES))]


# ── Rule sets ───────────────────────────────────────────────────────────────


@router.get("/rule-sets", response_model=list[RuleSetRead])
async def list_rule_sets(
    user: CurrentUser,
    session: DbSession,
    rule_type: str | None = Query(default=None, max_length=32),
    jurisdiction: str | None = Query(default=None, max_length=8),
    as_of: date | None = Query(default=None, description="Return the versions active on this date"),
) -> list[RuleSetRead]:
    """Statutory rule sets, every version.

    Passing `as_of` returns the versions that were active on that date — the
    same resolution a historical payroll run performs (FS-PAY-02).
    """
    return await rule_set_service.list_rule_sets(
        session, user, rule_type=rule_type, jurisdiction=jurisdiction, as_of=as_of
    )


@router.get("/rule-sets/standards", response_model=list[RuleStandardRead])
async def list_rule_standards(user: CurrentUser, session: DbSession) -> list[RuleStandardRead]:
    """AskMiraa's built-in payroll standards, each in force or replaced by the
    workspace's own version, so the Rule sets page shows every rule payroll uses."""
    return await rule_set_service.list_standards(session, user)


@router.post(
    "/rule-sets",
    response_model=RuleSetRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=ADMIN_ONLY,
)
async def create_rule_set(
    payload: RuleSetCreate, user: CurrentUser, session: DbSession, request: Request
) -> RuleSetRead:
    """Enter a new effective-dated version. It is unapproved and unused until signed off."""
    return await rule_set_service.create_rule_set(session, user, payload, request)


@router.post(
    "/rule-sets/{rule_set_id}/approve",
    response_model=RuleSetRead,
    dependencies=ADMIN_ONLY,
)
async def approve_rule_set(
    rule_set_id: uuid.UUID,
    payload: RuleSetApprove,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> RuleSetRead:
    """The Compliance SME's sign-off. Not by whoever entered the version."""
    return await rule_set_service.approve_rule_set(
        session,
        user,
        rule_set_id,
        attest=payload.attest,
        confirm=confirmation(session, user, "payroll.rule_change"),
        request=request,
    )


# ── Workspace payroll settings ──────────────────────────────────────────────


@router.get("/settings", response_model=PayrollSettingsRead)
async def get_payroll_settings(user: CurrentUser, session: DbSession) -> PayrollSettingsRead:
    """The workspace's payroll choices, such as paying Expense Genie claims with salary."""
    return await payroll_settings.get_settings(session, user.tenant_id)


@router.put("/settings", response_model=PayrollSettingsRead, dependencies=ADMIN_ONLY)
async def save_payroll_settings(
    payload: PayrollSettingsUpdate, user: CurrentUser, session: DbSession, request: Request
) -> PayrollSettingsRead:
    """Change them. A run computed before the change keeps what it has until recomputed."""
    result = await payroll_settings.save_settings(session, user, payload, request=request)
    await session.commit()
    return result


# ── Runs ────────────────────────────────────────────────────────────────────


@router.get("/runs", response_model=Page[PayrollRunRead])
async def list_runs(
    user: CurrentUser,
    session: DbSession,
    year: int | None = Query(default=None, ge=2000, le=2100),
    run_status: PayrollRunStatus | None = Query(default=None, alias="status"),
    # `computed` leaves out months imported as paid (a bank-file picker's list).
    origin: RunOrigin | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
) -> Page[PayrollRunRead]:
    rows, total = await run_service.list_runs(
        session,
        user,
        year=year,
        run_status=run_status,
        origin=origin,
        page=page,
        page_size=page_size,
    )
    return Page[PayrollRunRead](
        items=await payslip_service.run_reads(session, user, rows),
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/runs", response_model=PayrollRunRead, status_code=status.HTTP_201_CREATED)
async def create_run(
    payload: PayrollRunCreate, user: CurrentUser, session: DbSession, request: Request
) -> PayrollRunRead:
    run = await run_service.create_run(
        session,
        user,
        legal_entity_id=payload.legal_entity_id,
        period_year=payload.period_year,
        period_month=payload.period_month,
        run_type=payload.run_type,
        payment_date=payload.payment_date,
        employee_ids=payload.employee_ids or None,
        included_sources=payload.included_sources or None,
        reason=payload.reason,
        request=request,
    )
    return await payslip_service.run_read(session, user, run)


@router.get("/ledger-mappings", response_model=list[LedgerMappingRead])
async def list_ledger_mappings(
    user: CurrentUser, session: DbSession, run_id: uuid.UUID | None = None
) -> list[LedgerMappingRead]:
    """The tenant's ledger mapping, plus any line an approved run posts that is unmapped."""
    rows = await journal_service.mapping_status(session, user, run_id)
    return [LedgerMappingRead(**row) for row in rows]


@router.put("/ledger-mappings", response_model=list[LedgerMappingRead])
async def save_ledger_mappings(
    payload: LedgerMappingSave, user: CurrentUser, session: DbSession, request: Request
) -> list[LedgerMappingRead]:
    rows = await journal_service.save_mappings(
        session, user, [m.model_dump() for m in payload.mappings], request=request
    )
    return [LedgerMappingRead(**row) for row in rows]


@router.get("/runs/{run_id}/journal/zoho-books")
async def zoho_books_posting(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> dict[str, Any]:
    """Whether this run is already in Zoho Books, and whether it can be posted there."""
    return await zoho_books.run_posting_status(session, user, run_id)


@router.post("/runs/{run_id}/journal/zoho-books")
async def post_to_zoho_books(
    run_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    request: Request,
    by_department: bool = False,
) -> dict[str, Any]:
    """Post the approved run's journal straight into the connected Zoho Books, once."""
    return await zoho_books.post_run(
        session, user, run_id, by_department=by_department, request=request
    )


@router.get("/runs/{run_id}/journal/finance")
async def finance_posting(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> dict[str, Any]:
    """Whether this run is already in the linked Finance product, and whether it can be posted."""
    from app.services.connections import finance_books

    return await finance_books.run_posting_status(session, user, run_id)


@router.post("/runs/{run_id}/journal/finance")
async def post_to_finance(
    run_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    request: Request,
    by_department: bool = False,
) -> dict[str, Any]:
    """Post the approved run's journal into the linked Finance product, once."""
    from app.services.connections import finance_books

    return await finance_books.post_run(
        session, user, run_id, by_department=by_department, request=request
    )


@router.get("/runs/{run_id}/journal")
async def export_journal(
    run_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    request: Request,
    fmt: str = Query(default="csv", alias="format", pattern=r"^(csv|tally|zoho)$"),
    by_department: bool = False,
) -> Response:
    """An approved run as a journal voucher: generic CSV, Tally XML or Zoho Books CSV."""
    content, media_type, file_name = await journal_service.export_journal(
        session, user, run_id, fmt=fmt, by_department=by_department, request=request
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{file_name}"'},
    )


@router.get("/input-sources", response_model=list[InputSourceOptionRead])
async def list_input_sources() -> list[InputSourceOptionRead]:
    """The input sources an off-cycle, bonus or arrear run can draw on."""
    return [InputSourceOptionRead(key=key, label=label) for key, label in PROVIDER_KEYS.items()]


@router.get("/runs/{run_id}", response_model=PayrollRunRead)
async def get_run(run_id: uuid.UUID, user: CurrentUser, session: DbSession) -> PayrollRunRead:
    run = await run_service.get_run(session, user, run_id)
    return await payslip_service.run_read(session, user, run)


@router.post("/runs/{run_id}/compute", response_model=PayrollRunRead)
async def compute_run(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> PayrollRunRead:
    """Compute every payslip. Refuses an unlocked attendance period."""
    run = await run_service.compute_run(session, user, run_id, request=request)
    return await payslip_service.run_read(session, user, run)


@router.post("/runs/{run_id}/variances/acknowledge", response_model=PayrollRunRead)
async def acknowledge_variances(
    run_id: uuid.UUID,
    payload: VarianceBulkAcknowledge,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> PayrollRunRead:
    """Acknowledge several variances with one note. Already-acknowledged ones keep theirs."""
    run = await run_service.acknowledge_many_variances(
        session, user, run_id, payload.employee_ids, note=payload.note, request=request
    )
    return await payslip_service.run_read(session, user, run)


@router.post("/runs/{run_id}/variances/{employee_id}/acknowledge", response_model=PayrollRunRead)
async def acknowledge_variance(
    run_id: uuid.UUID,
    employee_id: uuid.UUID,
    payload: VarianceAcknowledge,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> PayrollRunRead:
    run = await run_service.acknowledge_variance(
        session, user, run_id, employee_id, note=payload.note, request=request
    )
    return await payslip_service.run_read(session, user, run)


@router.post("/runs/{run_id}/approve", response_model=PayrollRunRead)
async def approve_run(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> PayrollRunRead:
    """Maker-checker sign-off, with fresh proof of identity. Marks every consumed input."""
    run = await run_service.approve_run(
        session,
        user,
        run_id,
        confirm=confirmation(session, user, "payroll.run_approve"),
        request=request,
    )
    return await payslip_service.run_read(session, user, run)


@router.post("/runs/{run_id}/unlock", response_model=PayrollRunRead, dependencies=ADMIN_ONLY)
async def unlock_run(
    run_id: uuid.UUID,
    payload: RunUnlock,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> PayrollRunRead:
    """Reopen a locked run, with a reason and fresh proof of identity. Admins only.

    Everything approval marked paid is due again, so the run can be recomputed,
    deleted or approved again. Refused once payslips, money, the books or a
    return have gone out on its figures.
    """
    run = await unlock_service.unlock_run(
        session,
        user,
        run_id,
        reason=payload.reason,
        confirm=confirmation(session, user, "payroll.run_unlock"),
        request=request,
    )
    return await payslip_service.run_read(session, user, run)


@router.post("/runs/{run_id}/cancel", response_model=PayrollRunRead)
async def cancel_run(
    run_id: uuid.UUID,
    payload: RunCancel,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> PayrollRunRead:
    """Discard a run opened in error, before it is approved. Its payslips go; the row stays."""
    run = await run_service.cancel_run(
        session, user, run_id, reason=payload.reason, request=request
    )
    return await payslip_service.run_read(session, user, run)


@router.delete("/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_run(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> None:
    """Delete a run that is not locked yet (not approved), with its payslips.

    The month can then be opened and run again. A locked run is refused.
    """
    await run_service.delete_run(session, user, run_id, request=request)


@router.post("/runs/{run_id}/publish", response_model=PayrollRunRead)
async def publish_run(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> PayrollRunRead:
    """Release payslips to employees and notify them."""
    run = await run_service.publish_run(session, user, run_id, request=request)
    return await payslip_service.run_read(session, user, run)


@router.post("/runs/{run_id}/mark-paid", response_model=PayrollRunRead)
async def mark_paid(
    run_id: uuid.UUID,
    payload: RunMarkPaid,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> PayrollRunRead:
    run = await run_service.mark_paid(
        session, user, run_id, payment_date=payload.payment_date, request=request
    )
    return await payslip_service.run_read(session, user, run)


@router.get("/runs/{run_id}/register", response_model=RegisterRead)
async def run_register(run_id: uuid.UUID, user: CurrentUser, session: DbSession) -> RegisterRead:
    return await payslip_service.register(session, user, run_id)


@router.get("/runs/{run_id}/register.csv", response_model=None)
async def run_register_csv(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> Response:
    filename, content = await payslip_service.register_csv(session, user, run_id, request)
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/runs/{run_id}/register.xlsx", response_model=None)
async def run_register_xlsx(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> Response:
    """The month's salary register in Excel: every wage type, deduction and net pay."""
    filename, content = await register_xlsx_service.register_xlsx(session, user, run_id, request)
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/runs/{run_id}/challan-files/options", response_model=ChallanOptions)
async def challan_file_options(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> ChallanOptions:
    """What the locked run's people can be filtered by for the PF / ESI challan files."""
    return await challan_service.options(session, user, run_id)


@router.post("/runs/{run_id}/challan-files/preview", response_model=ChallanPreview)
async def challan_file_preview(
    run_id: uuid.UUID, payload: ChallanRequest, user: CurrentUser, session: DbSession
) -> ChallanPreview:
    """How many rows the file will hold, its totals, and who is left out and why."""
    return await challan_service.preview(session, user, run_id, payload.kind, payload.filters)


@router.post("/runs/{run_id}/challan-files/download", response_model=None)
async def challan_file_download(
    run_id: uuid.UUID,
    payload: ChallanRequest,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> Response:
    """The ESIC MC template (.xls) or PF ECR (.csv / .txt) for the chosen people."""
    filename, content, media_type = await challan_service.download(
        session, user, run_id, payload.kind, payload.filters, request
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/runs/{run_id}/payslips/{payslip_id}", response_model=PayslipRead)
async def run_payslip(
    run_id: uuid.UUID, payslip_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> PayslipRead:
    """One employee's payslip with the full computation trace."""
    return await payslip_service.hr_payslip(session, user, run_id, payslip_id)


@router.get("/runs/{run_id}/payslips/{payslip_id}/pdf", response_model=None)
async def run_payslip_pdf(
    run_id: uuid.UUID,
    payslip_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> Response:
    """The payslip as a PDF. HR's copy of somebody's pay is audited."""
    data, filename = await payslip_service.hr_payslip_pdf(
        session, user, run_id, payslip_id, request=request
    )
    return Response(
        content=data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
