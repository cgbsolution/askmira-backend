"""Joining announcement emails, strictly scoped to one legal entity.

When HR adds a new joiner and ticks either option on the checklist step:
- `notify_manager`: emails the joiner's reporting manager (same workspace).
- `notify_active_employees`: emails active employees in the **exact same**
  workspace (`tenant_id`) **and** legal entity (`legal_entity_id`). If the
  joiner has no legal entity assigned, nobody receives the company-wide email.

Emails go out after the joiner transaction commits and are never fatal: adding
a joiner succeeds even if the workspace has no mail relay configured.
"""

from __future__ import annotations

import logging
import uuid

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import tenant_filter
from app.models.audit import AuditAction
from app.models.employee import Employee, EmploymentStatus
from app.models.notifications import Channel, DigestMode
from app.models.org import LegalEntity
from app.models.tenant import Tenant
from app.models.user import User
from app.services import audit
from app.services.notifications import email_brand
from app.services.notifications.adapters import OutboundMessage
from app.services.notifications.dispatch import (
    email_adapter_for,
    email_wording,
    register_event,
    render,
)

logger = logging.getLogger(__name__)

MANAGER_EVENT = "onboarding.joiner.announced.manager"
TEAM_EVENT = "onboarding.joiner.announced"

register_event(
    MANAGER_EVENT,
    "New joiner reporting to you: {employee_name}",
    "{employee_name} ({employee_code}) is joining {company_name} on {joining_date}{role_line}."
    "\n\nWork email: {work_email}\n\nThey report directly to you.",
    preferences={Channel.EMAIL: DigestMode.IMMEDIATE, Channel.IN_APP: DigestMode.OFF},
)
register_event(
    TEAM_EVENT,
    "Welcome {employee_name} to {company_name}",
    "{employee_name} is joining {company_name} on {joining_date}{role_line}{manager_line}."
    "\n\nWork email: {work_email}\n\nPlease join us in welcoming {first_name} to the team.",
    preferences={Channel.EMAIL: DigestMode.IMMEDIATE, Channel.IN_APP: DigestMode.OFF},
)


def _clean_email(value: str | None) -> str | None:
    clean = (value or "").strip().lower()
    if not clean or "@" not in clean or any(ch in clean for ch in "\r\n,; "):
        return None
    return clean


async def count_legal_entity_recipients(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    legal_entity_id: uuid.UUID,
    *,
    exclude_employee_id: uuid.UUID | None = None,
) -> int:
    """Count active employees with a work email in one workspace + legal entity."""
    stmt = select(func.count(func.distinct(func.lower(Employee.work_email)))).where(
        tenant_filter(Employee, tenant_id),
        Employee.legal_entity_id == legal_entity_id,
        Employee.status == EmploymentStatus.ACTIVE,
        Employee.work_email.is_not(None),
        func.btrim(Employee.work_email) != "",
    )
    if exclude_employee_id is not None:
        stmt = stmt.where(Employee.id != exclude_employee_id)
    return int((await session.scalar(stmt)) or 0)


async def _collect_recipients(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    employee: Employee,
    *,
    notify_manager: bool,
    notify_active_employees: bool,
) -> tuple[tuple[str, str] | None, list[tuple[str, str]], str | None]:
    """Return `(manager_recipient, team_recipients, manager_name)`."""
    joiner_email = _clean_email(employee.work_email)
    seen: set[str] = {joiner_email} if joiner_email else set()

    manager_name: str | None = None
    manager_recipient: tuple[str, str] | None = None
    if employee.manager_id is not None:
        manager = await session.scalar(
            select(Employee).where(
                tenant_filter(Employee, tenant_id),
                Employee.id == employee.manager_id,
            )
        )
        if manager is not None:
            manager_name = manager.full_name
            manager_email = _clean_email(manager.work_email)
            if notify_manager and manager_email and manager_email not in seen:
                manager_recipient = (manager.full_name, manager_email)
                seen.add(manager_email)

    team_recipients: list[tuple[str, str]] = []
    if notify_active_employees and employee.legal_entity_id is not None:
        rows = (
            await session.execute(
                select(Employee.first_name, Employee.last_name, Employee.work_email).where(
                    tenant_filter(Employee, tenant_id),
                    Employee.legal_entity_id == employee.legal_entity_id,
                    Employee.status == EmploymentStatus.ACTIVE,
                    Employee.id != employee.id,
                    Employee.work_email.is_not(None),
                )
            )
        ).all()
        for first_name, last_name, raw_email in rows:
            addr = _clean_email(raw_email)
            if not addr or addr in seen:
                continue
            seen.add(addr)
            name = " ".join(part for part in (first_name, last_name) if part).strip() or addr
            team_recipients.append((name, addr))

    return manager_recipient, team_recipients, manager_name


async def send_joining_announcements(
    session: AsyncSession,
    user: User,
    employee_id: uuid.UUID,
    *,
    notify_manager: bool,
    notify_active_employees: bool,
    request: Request | None = None,
) -> tuple[int, str | None]:
    """Send requested joining announcements. Never raises.

    Returns `(sent_count, error_note)`.
    """
    if not notify_manager and not notify_active_employees:
        return 0, None

    employee = await session.scalar(
        select(Employee).where(
            tenant_filter(Employee, user.tenant_id),
            Employee.id == employee_id,
        )
    )
    if employee is None:
        return 0, "Employee record not found."

    if notify_active_employees and employee.legal_entity_id is None and not notify_manager:
        return 0, "No legal entity set, so no company email was sent."

    manager_recipient, team_recipients, manager_name = await _collect_recipients(
        session,
        user.tenant_id,
        employee,
        notify_manager=notify_manager,
        notify_active_employees=notify_active_employees,
    )
    if manager_recipient is None and not team_recipients:
        return 0, None

    company_name = "the team"
    if employee.legal_entity_id is not None:
        entity = await session.scalar(
            select(LegalEntity).where(
                tenant_filter(LegalEntity, user.tenant_id),
                LegalEntity.id == employee.legal_entity_id,
            )
        )
        if entity is not None and entity.name:
            company_name = entity.name
    if company_name == "the team":
        tenant = await session.get(Tenant, user.tenant_id)
        if tenant is not None and tenant.name:
            company_name = tenant.name

    joining_date = (
        employee.date_of_joining.strftime("%d %b %Y")
        if employee.date_of_joining is not None
        else "soon"
    )
    role_line = f" as {employee.designation}" if employee.designation else ""
    manager_line = f", reporting to {manager_name}" if manager_name else ""
    payload = {
        "employee_name": employee.full_name,
        "first_name": employee.first_name,
        "employee_code": employee.employee_code,
        "company_name": company_name,
        "joining_date": joining_date,
        "role_line": role_line,
        "manager_line": manager_line,
        "work_email": employee.work_email or "—",
    }

    try:
        adapter, relay = await email_adapter_for(session, user.tenant_id)
    except Exception:
        logger.warning(
            "Joining announcement adapter lookup failed for %s", employee.id, exc_info=True
        )
        return 0, "The configured mail relay could not be used."
    if relay == "console":
        logger.info("Joining announcement for %s not sent: no mail relay configured", employee.id)
        return 0, "No mail relay is set up for this workspace."

    manager_sent = 0
    team_sent = 0

    async def _send_group(event_key: str, targets: list[tuple[str, str]]) -> int:
        if not targets:
            return 0
        try:
            wording = await email_wording(session, user.tenant_id, event_key)
            if wording is None:
                return 0
            subject, body = render(wording[0], payload), render(wording[1], payload)
            rendered = await email_brand.compose(
                session, user.tenant_id, subject=subject, body=body, audience="employee"
            )
        except Exception:
            logger.warning("Joining announcement %s could not be built", event_key, exc_info=True)
            return 0
        sent = 0
        for name, address in targets:
            try:
                await adapter.send(
                    OutboundMessage(
                        recipient_name=name,
                        recipient_email=address,
                        recipient_phone=None,
                        subject=subject,
                        event_key=event_key,
                        **email_brand.as_message_fields(rendered),
                    )
                )
                sent += 1
            except Exception:
                logger.warning(
                    "Joining announcement %s to one recipient failed for %s",
                    event_key,
                    employee.id,
                    exc_info=True,
                )
        return sent

    if manager_recipient is not None:
        manager_sent = await _send_group(MANAGER_EVENT, [manager_recipient])
    if team_recipients:
        team_sent = await _send_group(TEAM_EVENT, team_recipients)

    total_sent = manager_sent + team_sent
    total_targets = (1 if manager_recipient is not None else 0) + len(team_recipients)
    error_note = None
    if total_sent == 0 and total_targets > 0:
        error_note = "The joining announcement email could not be sent."
    elif total_sent < total_targets:
        error_note = f"{total_sent} of {total_targets} joining emails were sent."

    try:
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            action=AuditAction.CREATE,
            entity_type="onboarding_announcement",
            entity_id=employee.id,
            actor=user,
            changes={
                "employee_code": employee.employee_code,
                "legal_entity_id": (
                    str(employee.legal_entity_id) if employee.legal_entity_id else None
                ),
                "notify_manager": notify_manager,
                "notify_active_employees": notify_active_employees,
                "manager_sent": manager_sent,
                "employees_sent": team_sent,
            },
            summary=f"Sent {total_sent} joining announcement email(s) for {employee.employee_code}",
            request=request,
        )
        await session.commit()
    except Exception:
        logger.warning("Joining announcement audit failed for %s", employee.id, exc_info=True)
        await session.rollback()

    return total_sent, error_note
