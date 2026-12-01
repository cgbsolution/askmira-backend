"""Insurance cards on an employee's record (the ESIC & insurance tab).

The person and HR read them; only HR and admins add, change or delete them.
The ESIC number is saved with the other identifiers, on
`PUT /employees/{id}/profile` (section `statutory`).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile, status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from app.core import permissions
from app.core.deps import CurrentUser, DbSession, require_roles
from app.schemas.employee_insurance import InsuranceCardRead, InsuranceCardWrite
from app.services import employee_insurance, uploads

router = APIRouter(prefix="/employees/{employee_id}/insurance-cards", tags=["core-hr"])

HR_ONLY = [Depends(require_roles(*permissions.HR_ROLES))]


def _details(
    kind: Annotated[str, Form(max_length=16)],
    insurer: Annotated[str | None, Form()] = None,
    policy_number: Annotated[str | None, Form()] = None,
    card_number: Annotated[str | None, Form()] = None,
    member_name: Annotated[str | None, Form()] = None,
    sum_insured: Annotated[str | None, Form()] = None,
    valid_from: Annotated[str | None, Form()] = None,
    valid_until: Annotated[str | None, Form()] = None,
    remarks: Annotated[str | None, Form()] = None,
) -> InsuranceCardWrite:
    """The card's fields from the form that also carries its file, checked as one."""
    try:
        return InsuranceCardWrite(
            kind=kind,
            insurer=insurer,
            policy_number=policy_number,
            card_number=card_number,
            member_name=member_name,
            sum_insured=sum_insured,
            valid_from=valid_from or None,
            valid_until=valid_until or None,
            remarks=remarks,
        )
    except ValidationError as exc:
        raise RequestValidationError(
            [
                {
                    **error,
                    "loc": ("body", *error["loc"]),
                    "msg": error["msg"].removeprefix("Value error, "),
                }
                for error in exc.errors()
            ]
        ) from exc


Details = Annotated[InsuranceCardWrite, Depends(_details)]
CardFile = Annotated[UploadFile | None, File()]


async def _bytes(file: UploadFile | None, session: DbSession, user: CurrentUser) -> bytes | None:
    return await uploads.read_file(file, session, user.tenant_id) if file is not None else None


@router.get("", response_model=list[InsuranceCardRead])
async def list_cards(
    employee_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> list[InsuranceCardRead]:
    """One person's cards: theirs to see, and HR's."""
    return await employee_insurance.list_cards(session, user, employee_id)


@router.post(
    "",
    response_model=InsuranceCardRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=HR_ONLY,
)
async def add_card(
    employee_id: uuid.UUID,
    details: Details,
    user: CurrentUser,
    session: DbSession,
    request: Request,
    file: CardFile = None,
) -> InsuranceCardRead:
    """Add a card, with its file (a PDF, PNG or JPEG) when there is one."""
    return await employee_insurance.add_card(
        session,
        user,
        employee_id,
        details,
        file=await _bytes(file, session, user),
        request=request,
    )


@router.put("/{card_id}", response_model=InsuranceCardRead, dependencies=HR_ONLY)
async def update_card(
    employee_id: uuid.UUID,
    card_id: uuid.UUID,
    details: Details,
    user: CurrentUser,
    session: DbSession,
    request: Request,
    file: CardFile = None,
    remove_file: Annotated[bool, Form()] = False,
) -> InsuranceCardRead:
    """Save every detail again. The file stays unless it is replaced or removed."""
    return await employee_insurance.update_card(
        session,
        user,
        employee_id,
        card_id,
        details,
        file=await _bytes(file, session, user),
        remove_file=remove_file,
        request=request,
    )


@router.delete(
    "/{card_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    dependencies=HR_ONLY,
)
async def delete_card(
    employee_id: uuid.UUID,
    card_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> None:
    await employee_insurance.delete_card(session, user, employee_id, card_id, request=request)


@router.get("/{card_id}/file", response_class=Response)
async def card_file(
    employee_id: uuid.UUID,
    card_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> Response:
    """The card's file, for the person and HR."""
    name, mime, data = await employee_insurance.card_file(
        session, user, employee_id, card_id, request=request
    )
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
