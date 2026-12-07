"""Reimbursement runs: the month's claims, paid apart from salary.

HR-gated at the router, like payroll runs. Thin: parse, gate, delegate to
`app.services.payroll.reimbursement_run`, serialise.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.core.deps import CurrentUser, DbSession, require_roles
from app.core.step_up import confirmation
from app.models.reimbursement_run import ReimbursementRunStatus
from app.models.user import UserRole
from app.schemas.common import Page
from app.schemas.reimbursement_run import (
    ReimbursementRunCreate,
    ReimbursementRunDetailRead,
    ReimbursementRunMarkPaid,
    ReimbursementRunRead,
)
from app.services.payroll import reimbursement_run as service

router = APIRouter(
    prefix="/payroll/reimbursement-runs",
    tags=["payroll"],
    dependencies=[Depends(require_roles(UserRole.ADMIN, UserRole.SUB_ADMIN))],
)


async def _read(session, user, run) -> ReimbursementRunRead:
    (view,) = await service.run_views(session, user, [run])
    return ReimbursementRunRead.model_validate(view.as_dict())


@router.get("", response_model=Page[ReimbursementRunRead])
async def list_runs(
    user: CurrentUser,
    session: DbSession,
    year: int | None = Query(default=None, ge=2000, le=2100),
    run_status: ReimbursementRunStatus | None = Query(default=None, alias="status"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
) -> Page[ReimbursementRunRead]:
    rows, total = await service.list_runs(
        session, user, year=year, run_status=run_status, page=page, page_size=page_size
    )
    views = await service.run_views(session, user, rows)
    return Page[ReimbursementRunRead](
        items=[ReimbursementRunRead.model_validate(view.as_dict()) for view in views],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=ReimbursementRunRead, status_code=status.HTTP_201_CREATED)
async def create_run(
    payload: ReimbursementRunCreate, user: CurrentUser, session: DbSession, request: Request
) -> ReimbursementRunRead:
    run = await service.create_run(
        session,
        user,
        legal_entity_id=payload.legal_entity_id,
        period_year=payload.period_year,
        period_month=payload.period_month,
        request=request,
    )
    return await _read(session, user, run)


@router.get("/{run_id}", response_model=ReimbursementRunDetailRead)
async def get_run(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> ReimbursementRunDetailRead:
    return ReimbursementRunDetailRead.model_validate(
        await service.run_detail(session, user, run_id)
    )


@router.post("/{run_id}/collect", response_model=ReimbursementRunRead)
async def collect_run(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> ReimbursementRunRead:
    """Read what is due from every source and replace the run's claims. Marks nothing paid."""
    run = await service.collect_run(session, user, run_id, request=request)
    return await _read(session, user, run)


@router.post("/{run_id}/approve", response_model=ReimbursementRunRead)
async def approve_run(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> ReimbursementRunRead:
    """Maker-checker sign-off, with fresh proof of identity. Marks every claim paid."""
    run = await service.approve_run(
        session,
        user,
        run_id,
        confirm=confirmation(session, user, "reimbursement.run_approve"),
        request=request,
    )
    return await _read(session, user, run)


@router.post("/{run_id}/mark-paid", response_model=ReimbursementRunRead)
async def mark_paid(
    run_id: uuid.UUID,
    payload: ReimbursementRunMarkPaid,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> ReimbursementRunRead:
    run = await service.mark_paid(
        session, user, run_id, payment_date=payload.payment_date, request=request
    )
    return await _read(session, user, run)


@router.delete("/{run_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_run(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> None:
    """Delete a run that is not locked yet, with its claims (none of them were marked paid)."""
    await service.delete_run(session, user, run_id, request=request)


@router.get("/{run_id}/sheet.xlsx", response_model=None)
async def run_sheet(
    run_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> Response:
    """Who is paid what, with their salary account, and every claim. Audited."""
    filename, content = await service.run_xlsx(session, user, run_id, request)
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )
