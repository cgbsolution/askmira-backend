"""A new joiner's joining form, from the link in their email: no sign-in.

The token in the path names one form sent to one person. GET only shows the
form (mail scanners open links) and never the answers already given; POST
takes the answers and the documents, as multipart: an `answers` part holding
JSON, and each file in a part named `file:<field key>`. See
app.services.onboarding.joining_forms.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status
from starlette.datastructures import UploadFile

from app.core.deps import DbSession
from app.schemas.joining_form import JoiningPublicForm
from app.services.onboarding import joining_forms

router = APIRouter(prefix="/public/joining-forms", tags=["onboarding"])

_FILE_PREFIX = "file:"


@router.get("/{token}", response_model=JoiningPublicForm)
async def describe(token: str, session: DbSession, request: Request) -> JoiningPublicForm:
    """The form to fill, and whether it is still open."""
    return JoiningPublicForm(**await joining_forms.public_form(session, token, request))


@router.post("/{token}")
async def send_back(token: str, session: DbSession, request: Request) -> dict:
    """The answers and documents. Once taken, the form is closed to the link."""
    try:
        form = await request.form(max_files=60, max_fields=400)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The form could not be read. Reload the page and try again.",
        ) from exc
    answers = form.get("answers")
    files: list[tuple[str, UploadFile]] = []
    for name, value in form.multi_items():
        # An empty file box still sends a part, with no name and no bytes.
        if (
            name.startswith(_FILE_PREFIX)
            and isinstance(value, UploadFile)
            and (value.filename or value.size)
        ):
            files.append((name[len(_FILE_PREFIX) :], value))
    row, keys = await joining_forms.submit(
        session,
        token,
        request,
        answers_json=answers if isinstance(answers, str) else None,
        uploads_by_field=files,
    )
    try:
        await session.commit()
    except Exception:
        await joining_forms.remove_files(keys)
        raise
    await joining_forms.email_submitted(session, row)
    return {"state": "submitted", "submitted_at": row.submitted_at}
