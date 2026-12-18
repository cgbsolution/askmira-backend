"""Adding a new joiner: the record, the checklist and the login in one go.

HR used to do this in three places — People → Add employee, Settings → Users
for a login, then Onboarding → Start onboarding, picking the person they had
just created out of the whole company. Here it is one transaction, so a
checklist that cannot start (an inactive one, say) leaves no half-set-up
record behind, and a login is never created for a record that was refused.

The order inside matters: the checklist starts before the login is created,
so the welcome email can already tell the joiner what is waiting for them.
"""

from __future__ import annotations

import uuid
from datetime import date

from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions
from app.core.deps import tenant_scoped
from app.models.attendance import Shift, ShiftAssignment
from app.models.audit import AuditAction
from app.models.employee import Employee, EmployeeProfile
from app.models.user import User, UserRole
from app.schemas.onboarding import JoinerCreate, JoinerCreated, PlanCreate
from app.schemas.platform_admin import ManagedUserCreate
from app.services import audit
from app.services import employee as employee_service
from app.services.identity import users as user_admin
from app.services.onboarding import joining_forms, rules
from app.services.onboarding import service as onboarding

__all__ = ["add_joiner"]


async def add_joiner(
    session: AsyncSession,
    user: User,
    payload: JoinerCreate,
    *,
    request: Request | None = None,
) -> JoinerCreated:
    """Create the joiner's record, start their checklist and give them a login.

    Does not commit: the router does, once, for all three.
    """
    permissions.require_hr(user, detail="Only HR adds new joiners.")
    if payload.create_login and not permissions.is_admin(user):
        raise permissions.forbidden(
            "Only an admin gives people a login. Add the joiner without one; an admin "
            "can create it later from their profile."
        )
    joining = payload.employee.date_of_joining
    if joining is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A new joiner needs a date of joining.",
        )

    record = payload.employee.model_copy(
        update={"status": rules.joining_status(joining, rules.india_today())}
    )
    employee = await employee_service.create_employee(
        session, user, record, request=request, commit=False
    )

    shift_name = None
    if payload.shift_id is not None:
        shift_name = await _give_work_week(
            session, user, employee, payload.shift_id, joining, request
        )

    snapshot = (
        {"source": "AnytimeHire", "anytimehire_candidate_id": payload.candidate_code.upper()}
        if payload.candidate_code
        else {}
    )
    copied: list[str] = []
    if payload.joining_request_id is not None:
        copied = await joining_forms.apply_to_joiner(
            session,
            user,
            payload.joining_request_id,
            employee,
            hiring_snapshot=snapshot,
            request=request,
        )
    elif snapshot:
        session.add(
            EmployeeProfile(
                tenant_id=user.tenant_id,
                employee_id=employee.id,
                personal={},
                addresses={},
                emergency_contacts=[],
                family_members=[],
                nominees=[],
                education=[],
                previous_employment=[],
                hiring_snapshot=snapshot,
            )
        )
        await session.flush()

    plan = None
    if payload.template_id is not None:
        plan = await onboarding.start_plan(
            session,
            user,
            PlanCreate(
                employee_id=employee.id,
                template_id=payload.template_id,
                buddy_employee_id=payload.buddy_employee_id,
                skip_task_ids=payload.skip_task_ids,
                it_items=payload.it_items,
            ),
            request=request,
        )

    login = None
    if payload.create_login:
        login = await user_admin.create_user(
            session,
            user,
            ManagedUserCreate(
                email=employee.work_email,
                full_name=employee.full_name,
                role=UserRole.EMPLOYEE,
                employee_id=employee.id,
                send_welcome_email=payload.send_welcome_email,
            ),
            request=request,
            commit=False,
        )

    return JoinerCreated(
        employee_id=employee.id,
        employee_code=employee.employee_code,
        employee_name=employee.full_name,
        status=employee.status,
        plan_id=plan.id if plan else None,
        checklist_name=plan.template_name if plan else None,
        login=login,
        shift_name=shift_name,
        copied_from_form=copied,
    )


async def _give_work_week(
    session: AsyncSession,
    user: User,
    employee: Employee,
    shift_id: uuid.UUID,
    joining: date,
    request: Request | None,
) -> str:
    """Their shift from the joining date: its weekly offs are their week off.

    The same checks as Attendance → Assignments; a new record has no earlier
    assignment to close. No commit: the joiner is one transaction.
    """
    from app.services.attendance import qualifications

    shift = await session.scalar(
        tenant_scoped(select(Shift).where(Shift.id == shift_id), Shift, user)
    )
    if shift is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Shift not found")
    if not shift.active:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Shift {shift.code} is inactive. Choose another work week.",
        )
    await qualifications.require_qualified(
        session, user, employee.id, [shift], joining, who=employee.employee_code
    )
    row = ShiftAssignment(
        tenant_id=user.tenant_id, employee_id=employee.id, shift_id=shift.id, effective_from=joining
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        action=AuditAction.CREATE,
        entity_type="shift_assignment",
        entity_id=row.id,
        actor=user,
        changes={
            "employee_id": str(employee.id),
            "shift_id": str(shift.id),
            "effective_from": joining.isoformat(),
            "effective_to": None,
            "closed": 0,
        },
        summary=f"Assigned {employee.employee_code} to shift {shift.code} from {joining}",
        request=request,
    )
    return f"{shift.name}"
