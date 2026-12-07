"""The workspace's own payroll choices, kept on the tenant.

One today: whether approved Expense Genie claims are paid in AskMiraa. On, a
claim is collected into the month's reimbursement run (never the payslip: since
December 2026 claims are not paid with salary) and is marked Paid in Expense
Genie when that run is approved. Off, AskMiraa leaves those claims alone and
finance pays them from Expense Genie.

The default is on, which is how it behaved before the switch existed. The key
keeps its old name, `pay_expense_genie_claims`.
Every change writes its audit entry in the same transaction as the change.
"""

from __future__ import annotations

import uuid

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditAction
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.payroll_run import PayrollSettingsRead, PayrollSettingsUpdate
from app.services import audit

__all__ = ["get_settings", "pays_expense_genie_claims", "save_settings"]

_KEY = "payroll"


def _read(tenant: Tenant | None) -> PayrollSettingsRead:
    raw = ((tenant.settings or {}).get(_KEY) or {}) if tenant is not None else {}
    value = raw.get("pay_expense_genie_claims", True) if isinstance(raw, dict) else True
    return PayrollSettingsRead(pay_expense_genie_claims=value is not False)


async def get_settings(session: AsyncSession, tenant_id: uuid.UUID) -> PayrollSettingsRead:
    return _read(await session.get(Tenant, tenant_id))


async def pays_expense_genie_claims(session: AsyncSession, tenant_id: uuid.UUID) -> bool:
    return (await get_settings(session, tenant_id)).pay_expense_genie_claims


async def save_settings(
    session: AsyncSession,
    user: User,
    payload: PayrollSettingsUpdate,
    *,
    request: Request | None = None,
) -> PayrollSettingsRead:
    tenant = await session.get(Tenant, user.tenant_id)
    if tenant is None:  # pragma: no cover - a signed-in user always has a tenant
        raise ValueError("No workspace")
    before = _read(tenant)
    after = PayrollSettingsRead(
        pay_expense_genie_claims=(
            before.pay_expense_genie_claims
            if payload.pay_expense_genie_claims is None
            else payload.pay_expense_genie_claims
        )
    )
    if after == before:
        return before
    stored = dict(tenant.settings or {})
    section = dict(stored.get(_KEY) or {}) if isinstance(stored.get(_KEY), dict) else {}
    section["pay_expense_genie_claims"] = after.pay_expense_genie_claims
    stored[_KEY] = section
    tenant.settings = stored
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        actor=user,
        action=AuditAction.UPDATE,
        entity_type="payroll_settings",
        entity_id=tenant.id,
        changes={"before": before.model_dump(mode="json"), "after": after.model_dump(mode="json")},
        summary=(
            "Approved Expense Genie claims are paid in AskMiraa's reimbursement runs again"
            if after.pay_expense_genie_claims
            else "Approved Expense Genie claims are no longer paid in AskMiraa"
        ),
        request=request,
    )
    return after
