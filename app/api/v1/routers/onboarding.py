"""Onboarding: checklists, new joiners' plans, and the tasks on them.

Thin: parse, gate, delegate to `app.services.onboarding.service`, serialise.
Checklists and the new-joiner list are HR's. Everybody signed in reaches their
own onboarding (`/onboarding/me`) and the tasks assigned to them
(`/onboarding/my-tasks`) — a pre-joiner with a login included, which is why no
route here depends on employment status. Who may complete, skip or reassign a
particular task is decided per task in the service.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Path, Query, Request, Response, UploadFile, status

from app.core import permissions
from app.core.deps import CurrentUser, DbSession, require_roles
from app.models.onboarding import OnboardingPlanStatus
from app.schemas.joining_form import (
    JoiningPrefill,
    JoiningRequestDetail,
    JoiningRequestRead,
    JoiningSend,
    JoiningSent,
    JoiningTarget,
    JoiningTemplateRead,
    JoiningTemplateWrite,
)
from app.schemas.onboarding import (
    JoinerCreate,
    JoinerCreated,
    MyTaskRead,
    OnboardingMe,
    OnboardingSummary,
    OwnerCandidate,
    PlanCancel,
    PlanCreate,
    PlanDetail,
    PlanRead,
    TaskComplete,
    TaskRead,
    TaskSkip,
    TaskUpdate,
    TemplateCreate,
    TemplateRead,
    TemplateUpdate,
)
from app.services import uploads
from app.services.onboarding import announcements, joiners, joining_forms, linked_hires
from app.services.onboarding import service as onboarding

router = APIRouter(prefix="/onboarding", tags=["onboarding"])

HR_ONLY = [Depends(require_roles(*permissions.HR_ROLES))]


@router.get("/linked-hires", dependencies=HR_ONLY)
async def hired_in_the_interview_tool(user: CurrentUser, session: DbSession) -> dict:
    """Candidates hired in AnytimeHire who are not in the directory yet, to add as joiners."""
    return await linked_hires.list_hires(session, user)


@router.get("/linked-candidates", dependencies=HR_ONLY)
async def candidates_in_the_interview_tool(
    user: CurrentUser,
    session: DbSession,
    q: Annotated[str, Query(max_length=100)] = "",
) -> dict:
    """AnytimeHire candidates by Candidate ID, name or email, to fill the Add employee form."""
    return await linked_hires.search_candidates(session, user, q)


# ── Joining forms (HR) ──────────────────────────────────────────────────────
# Templates first: "/joining-forms/templates" must not be read as a form's id.


def _inline(name: str) -> str:
    """A download header that survives any file name the joiner's computer gave."""
    plain = "".join(ch for ch in name if 32 <= ord(ch) < 127 and ch not in '"\\') or "document"
    return f"inline; filename=\"{plain}\"; filename*=UTF-8''{quote(name)}"


@router.get(
    "/joining-forms/templates", response_model=list[JoiningTemplateRead], dependencies=HR_ONLY
)
async def list_joining_templates(
    user: CurrentUser,
    session: DbSession,
    include_inactive: bool = Query(default=False),
) -> list[JoiningTemplateRead]:
    """Every joining form; the first look installs the standard one."""
    rows = await joining_forms.list_templates(session, user, include_inactive=include_inactive)
    await session.commit()
    return [JoiningTemplateRead(**row) for row in rows]


@router.get("/joining-forms/targets", response_model=list[JoiningTarget], dependencies=HR_ONLY)
async def joining_targets() -> list[JoiningTarget]:
    """The parts of the employee record a joining form's answers can fill."""
    return [JoiningTarget(**row) for row in joining_forms.targets()]


@router.post(
    "/joining-forms/templates",
    response_model=JoiningTemplateRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=HR_ONLY,
)
async def create_joining_template(
    payload: JoiningTemplateWrite, user: CurrentUser, session: DbSession, request: Request
) -> JoiningTemplateRead:
    row = await joining_forms.save_template(session, user, payload, request=request)
    await session.commit()
    return JoiningTemplateRead(**await joining_forms.get_template(session, user, row.id))


@router.get(
    "/joining-forms/templates/{template_id}",
    response_model=JoiningTemplateRead,
    dependencies=HR_ONLY,
)
async def get_joining_template(
    template_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> JoiningTemplateRead:
    return JoiningTemplateRead(**await joining_forms.get_template(session, user, template_id))


@router.put(
    "/joining-forms/templates/{template_id}",
    response_model=JoiningTemplateRead,
    dependencies=HR_ONLY,
)
async def update_joining_template(
    template_id: uuid.UUID,
    payload: JoiningTemplateWrite,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> JoiningTemplateRead:
    """Forms already sent keep the fields they were sent with."""
    await joining_forms.save_template(
        session, user, payload, template_id=template_id, request=request
    )
    await session.commit()
    return JoiningTemplateRead(**await joining_forms.get_template(session, user, template_id))


@router.get("/joining-forms", response_model=list[JoiningRequestRead], dependencies=HR_ONLY)
async def list_joining_forms(
    user: CurrentUser,
    session: DbSession,
    state: Literal["submitted"] | None = Query(default=None),
) -> list[JoiningRequestRead]:
    """Every joining form sent; `state=submitted` for only those sent back (Add employees)."""
    rows = await joining_forms.list_requests(session, user, state=state)
    return [JoiningRequestRead(**row) for row in rows]


async def _sent(session, user, row, token: str) -> JoiningSent:
    emailed = await joining_forms.email_invite(session, row, token)
    read = await joining_forms.read_one(session, user, row)
    return JoiningSent(**read, emailed=emailed, link=joining_forms.link_for(token))


@router.post(
    "/joining-forms",
    response_model=JoiningSent,
    status_code=status.HTTP_201_CREATED,
    dependencies=HR_ONLY,
)
async def send_joining_form(
    payload: JoiningSend, user: CurrentUser, session: DbSession, request: Request
) -> JoiningSent:
    """Email a joining form's link. The link comes back too, for HR to pass on
    when no email could go."""
    row, token = await joining_forms.send(session, user, payload, request=request)
    await session.commit()
    return await _sent(session, user, row, token)


@router.get(
    "/joining-forms/{request_id}", response_model=JoiningRequestDetail, dependencies=HR_ONLY
)
async def get_joining_form(
    request_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> JoiningRequestDetail:
    """Every answer. The read is audited: it carries bank, PAN and Aadhaar numbers."""
    detail = await joining_forms.detail(session, user, request_id)
    await session.commit()
    return JoiningRequestDetail(**detail)


@router.post("/joining-forms/{request_id}/resend", response_model=JoiningSent, dependencies=HR_ONLY)
async def resend_joining_form(
    request_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> JoiningSent:
    """A new link for two more days; the older email's link stops working."""
    row, token = await joining_forms.resend(session, user, request_id, request=request)
    await session.commit()
    return await _sent(session, user, row, token)


@router.post(
    "/joining-forms/{request_id}/cancel",
    response_model=JoiningRequestRead,
    dependencies=HR_ONLY,
)
async def cancel_joining_form(
    request_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> JoiningRequestRead:
    row = await joining_forms.cancel(session, user, request_id, request=request)
    await session.commit()
    return JoiningRequestRead(**await joining_forms.read_one(session, user, row))


@router.delete(
    "/joining-forms/{request_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    dependencies=HR_ONLY,
)
async def delete_joining_form(
    request_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> None:
    """The form and its answers. Documents already in a joiner's vault stay."""
    keys = await joining_forms.delete(session, user, request_id, request=request)
    await session.commit()
    await joining_forms.remove_files(keys)


@router.get(
    "/joining-forms/{request_id}/prefill", response_model=JoiningPrefill, dependencies=HR_ONLY
)
async def joining_form_prefill(
    request_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> JoiningPrefill:
    """What the Add employee form starts with from a form sent back."""
    return JoiningPrefill(**await joining_forms.prefill(session, user, request_id))


@router.get("/joining-forms/{request_id}/files/{field_key}/{index}", dependencies=HR_ONLY)
async def joining_form_file(
    request_id: uuid.UUID,
    field_key: Annotated[str, Path(max_length=60)],
    index: Annotated[int, Path(ge=0, le=100)],
    user: CurrentUser,
    session: DbSession,
) -> Response:
    name, mime, data = await joining_forms.file_download(
        session, user, request_id, field_key, index
    )
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Content-Disposition": _inline(name),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


async def _task_read(session, user, task_id: uuid.UUID) -> TaskRead:
    return TaskRead(**await onboarding.task_read(session, user, task_id))


# ── The caller's own ────────────────────────────────────────────────────────


@router.get("/me", response_model=OnboardingMe)
async def my_onboarding(user: CurrentUser, session: DbSession) -> OnboardingMe:
    """My onboarding plan and every task on it. `plan` is null when I have none."""
    plan = await onboarding.my_onboarding(session, user)
    return OnboardingMe(plan=PlanDetail(**plan) if plan else None)


@router.get("/me/summary", response_model=OnboardingSummary)
async def my_summary(user: CurrentUser, session: DbSession) -> OnboardingSummary:
    return OnboardingSummary(**await onboarding.my_summary(session, user))


@router.get("/my-tasks", response_model=list[MyTaskRead])
async def my_tasks(
    user: CurrentUser,
    session: DbSession,
    include_done: bool = Query(default=False),
) -> list[MyTaskRead]:
    """Tasks on other people's onboarding assigned to me: manager, buddy, IT, HR work."""
    rows = await onboarding.my_tasks(session, user, include_done=include_done)
    return [MyTaskRead(**row) for row in rows]


# ── Checklists (HR) ─────────────────────────────────────────────────────────


@router.get("/templates", response_model=list[TemplateRead], dependencies=HR_ONLY)
async def list_templates(user: CurrentUser, session: DbSession) -> list[TemplateRead]:
    return [TemplateRead(**row) for row in await onboarding.list_templates(session, user)]


@router.post(
    "/templates",
    response_model=TemplateRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=HR_ONLY,
)
async def create_template(
    payload: TemplateCreate, user: CurrentUser, session: DbSession, request: Request
) -> TemplateRead:
    template = await onboarding.create_template(session, user, payload, request=request)
    await session.commit()
    return TemplateRead(**await onboarding.get_template(session, user, template.id))


@router.post(
    "/templates/standard",
    response_model=TemplateRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=HR_ONLY,
)
async def create_standard_template(
    user: CurrentUser, session: DbSession, request: Request
) -> TemplateRead:
    """Build the standard Indian checklist, which HR then edits to fit."""
    template = await onboarding.create_standard_template(session, user, request=request)
    await session.commit()
    return TemplateRead(**await onboarding.get_template(session, user, template.id))


@router.get("/templates/{template_id}", response_model=TemplateRead, dependencies=HR_ONLY)
async def get_template(
    template_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> TemplateRead:
    return TemplateRead(**await onboarding.get_template(session, user, template_id))


@router.put("/templates/{template_id}", response_model=TemplateRead, dependencies=HR_ONLY)
async def update_template(
    template_id: uuid.UUID,
    payload: TemplateUpdate,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> TemplateRead:
    await onboarding.update_template(session, user, template_id, payload, request=request)
    await session.commit()
    return TemplateRead(**await onboarding.get_template(session, user, template_id))


@router.delete(
    "/templates/{template_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    dependencies=HR_ONLY,
)
async def delete_template(
    template_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> None:
    await onboarding.delete_template(session, user, template_id, request=request)
    await session.commit()


@router.get("/owner-candidates", response_model=list[OwnerCandidate], dependencies=HR_ONLY)
async def owner_candidates(user: CurrentUser, session: DbSession) -> list[OwnerCandidate]:
    return [OwnerCandidate(**row) for row in await onboarding.owner_candidates(session, user)]


# ── Plans ───────────────────────────────────────────────────────────────────


@router.get("/plans", response_model=list[PlanRead], dependencies=HR_ONLY)
async def list_plans(
    user: CurrentUser,
    session: DbSession,
    plan_status: OnboardingPlanStatus | None = Query(default=None, alias="status"),
    department_id: uuid.UUID | None = None,
) -> list[PlanRead]:
    rows = await onboarding.list_plans(
        session, user, plan_status=plan_status, department_id=department_id
    )
    return [PlanRead(**row) for row in rows]


@router.post(
    "/plans",
    response_model=PlanDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=HR_ONLY,
)
async def start_plan(
    payload: PlanCreate, user: CurrentUser, session: DbSession, request: Request
) -> PlanDetail:
    """Start onboarding: tasks dated from the joining date, assignees resolved and told."""
    plan = await onboarding.start_plan(session, user, payload, request=request)
    await session.commit()
    return PlanDetail(**await onboarding.plan_detail(session, user, plan.id))


@router.get("/joiners/announcement-count", dependencies=HR_ONLY)
async def announcement_count(
    legal_entity_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> dict[str, int]:
    """Active employees with a work email in one legal entity of this workspace."""
    count = await announcements.count_legal_entity_recipients(
        session, user.tenant_id, legal_entity_id
    )
    return {"count": count}


@router.post(
    "/joiners",
    response_model=JoinerCreated,
    status_code=status.HTTP_201_CREATED,
    dependencies=HR_ONLY,
)
async def add_joiner(
    payload: JoinerCreate, user: CurrentUser, session: DbSession, request: Request
) -> JoinerCreated:
    """Add a new joiner: their record, checklist and login, in one transaction."""
    created = await joiners.add_joiner(session, user, payload, request=request)
    await session.commit()
    if payload.notify_manager or payload.notify_active_employees:
        sent, error = await announcements.send_joining_announcements(
            session,
            user,
            created.employee_id,
            notify_manager=payload.notify_manager,
            notify_active_employees=payload.notify_active_employees,
            request=request,
        )
        created.announcement_sent = sent
        created.announcement_error = error
    return created


@router.get("/plans/{plan_id}", response_model=PlanDetail)
async def get_plan(plan_id: uuid.UUID, user: CurrentUser, session: DbSession) -> PlanDetail:
    """HR, the joiner, their buddy, their reporting line, or anyone holding a task on it."""
    return PlanDetail(**await onboarding.plan_detail(session, user, plan_id))


@router.post("/plans/{plan_id}/cancel", response_model=PlanDetail, dependencies=HR_ONLY)
async def cancel_plan(
    plan_id: uuid.UUID,
    payload: PlanCancel,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> PlanDetail:
    await onboarding.cancel_plan(session, user, plan_id, reason=payload.reason, request=request)
    await session.commit()
    return PlanDetail(**await onboarding.plan_detail(session, user, plan_id))


# ── Tasks ───────────────────────────────────────────────────────────────────


@router.post("/tasks/{task_id}/complete", response_model=TaskRead)
async def complete_task(
    task_id: uuid.UUID,
    payload: TaskComplete,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> TaskRead:
    await onboarding.complete_task(session, user, task_id, note=payload.note, request=request)
    await session.commit()
    return await _task_read(session, user, task_id)


@router.post("/tasks/{task_id}/form", response_model=TaskRead)
async def generate_form(
    task_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> TaskRead:
    """Generate a form task's statutory form from the joiner's profile, to sign."""
    await onboarding.issue_form(session, user, task_id, request=request)
    return await _task_read(session, user, task_id)


@router.post("/tasks/{task_id}/document", response_model=TaskRead)
async def upload_document(
    task_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    request: Request,
    file: Annotated[UploadFile, File()],
) -> TaskRead:
    """Upload a PDF, PNG or JPEG for a document task; it lands in the joiner's vault.

    Also takes a replacement for a document HR rejected (`can_reupload`).
    """
    # One byte past the limit is enough to know it is over the limit.
    data = await uploads.read_file(file, session, user.tenant_id)
    await onboarding.upload_for_task(session, user, task_id, data=data, request=request)
    return await _task_read(session, user, task_id)


@router.get("/tasks/{task_id}/document")
async def download_document(
    task_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> Response:
    filename, mime, data = await onboarding.task_document(session, user, task_id, request=request)
    return Response(
        content=data,
        media_type=mime,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/tasks/{task_id}/helpdesk", response_model=TaskRead, dependencies=HR_ONLY)
async def send_task_to_helpdesk(
    task_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> TaskRead:
    """Send one IT task to CGB Helpdesk now (`can_send_to_helpdesk`): one that failed
    when the plan started, or never went. The task's `helpdesk_state` says how it went.
    """
    await onboarding.send_task_to_helpdesk(session, user, task_id, request=request)
    await session.commit()
    return await _task_read(session, user, task_id)


@router.post("/tasks/{task_id}/skip", response_model=TaskRead, dependencies=HR_ONLY)
async def skip_task(
    task_id: uuid.UUID,
    payload: TaskSkip,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> TaskRead:
    await onboarding.skip_task(session, user, task_id, reason=payload.reason, request=request)
    await session.commit()
    return await _task_read(session, user, task_id)


@router.patch("/tasks/{task_id}", response_model=TaskRead, dependencies=HR_ONLY)
async def update_task(
    task_id: uuid.UUID,
    payload: TaskUpdate,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> TaskRead:
    """Reassign a task, move its due date, or both."""
    await onboarding.update_task(
        session,
        user,
        task_id,
        assignee_user_id=payload.assignee_user_id,
        due_date=payload.due_date,
        request=request,
    )
    await session.commit()
    return await _task_read(session, user, task_id)
