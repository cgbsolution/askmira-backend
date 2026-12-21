"""Opening a linked product (the interview tool, the expense tool, the helpdesk) from the
portal, reading its records as portal pages, and raising and answering helpdesk tickets."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.core.deps import CurrentUser, DbSession
from app.services import uploads
from app.services.products import helpdesk, ticket_emails, views
from app.services.products import service as products

router = APIRouter(prefix="/products", tags=["products"])


@router.get("/roles/me")
async def my_product_roles(user: CurrentUser, session: DbSession) -> dict[str, dict[str, str]]:
    """The caller's role in each linked product that keeps its own (Saleinx, ProcureFlow) or
    names its IT team (the helpdesk, or else the IT department here): what the portal's menu
    offers them there."""
    return {"roles": await products.my_roles(session, user)}


@router.post("/{product}/launch")
async def launch(
    product: str, user: CurrentUser, session: DbSession, to: str | None = None
) -> dict[str, str]:
    """A one-time link, good for 60 seconds, that signs the caller in to the product.

    `to`: a page inside the product to land on, such as a job's candidates.
    """
    return await products.launch(session, user, product, to=to)


@router.get("/{product}/views/{view}")
async def product_view(
    product: str,
    view: str,
    user: CurrentUser,
    session: DbSession,
    status: str | None = None,
    query: str | None = None,
    scope: str | None = None,
    stage: str | None = Query(default=None, max_length=20),
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    page: int | None = Query(default=None, ge=1, le=2000),
) -> dict[str, Any]:
    """One page of a linked product's records (claims, jobs…), read live as the caller.

    `page` turns the pages of a long list (the helpdesk's tickets and assets).
    """
    params = {
        "status": status,
        "query": query,
        "scope": scope,
        "stage": stage,
        "from": from_,
        "to": to,
        "page": str(page) if page else None,
    }
    return await views.render(
        session, user, product, view, {k: v for k, v in params.items() if v is not None}
    )


# ── CGB Helpdesk: one ticket, the Raise a ticket form, replies ───────────────


class HelpdeskTicketCreate(BaseModel):
    """A ticket raised from the portal, as the helpdesk's own New Ticket form takes it."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    subject: str = Field(min_length=3, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    category: str = Field(min_length=1, max_length=200)
    sub_category: str | None = Field(default=None, max_length=200)
    priority: Literal["low", "medium", "high"]
    location: str | None = Field(default=None, max_length=200)
    contact: str | None = Field(default=None, max_length=30)
    link: str | None = Field(default=None, max_length=500)
    asset_id: str | None = Field(default=None, max_length=64)


class HelpdeskReplyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    message: str = Field(min_length=1, max_length=4000)


@router.get("/helpdesk/ticket-options")
async def helpdesk_ticket_options(user: CurrentUser, session: DbSession) -> dict[str, Any]:
    """What the Raise a ticket form offers the caller: categories, priorities, their assets."""
    return await helpdesk.options(session, user)


@router.post("/helpdesk/tickets", status_code=201)
async def raise_helpdesk_ticket(
    payload: HelpdeskTicketCreate, user: CurrentUser, session: DbSession, request: Request
) -> dict[str, Any]:
    """Raise a ticket in the helpdesk as the caller."""
    return await helpdesk.raise_ticket(
        session, user, payload.model_dump(exclude_none=True), request=request
    )


@router.get("/helpdesk/tickets/{ticket_id}")
async def helpdesk_ticket(ticket_id: str, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    """One ticket and its conversation, read live from the helpdesk as the caller."""
    return await helpdesk.ticket(session, user, ticket_id)


@router.post("/helpdesk/tickets/{ticket_id}/replies", status_code=201)
async def reply_on_helpdesk_ticket(
    ticket_id: str,
    payload: HelpdeskReplyCreate,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> dict[str, Any]:
    """Write on a ticket's conversation as the caller."""
    return await helpdesk.reply(session, user, ticket_id, payload.message, request=request)


# ── The conversation by email about the onboarding task a ticket is for ──────


@router.get("/helpdesk/tickets/{ticket_id}/emails")
async def helpdesk_ticket_emails(
    ticket_id: str, user: CurrentUser, session: DbSession
) -> dict[str, Any]:
    """The emails sent from this ticket, and what the caller may do: write, finish the task."""
    return await ticket_emails.read(session, user, ticket_id)


@router.post("/helpdesk/tickets/{ticket_id}/emails", status_code=201)
async def send_helpdesk_ticket_email(
    ticket_id: str,
    user: CurrentUser,
    session: DbSession,
    request: Request,
    message: Annotated[str, Form(min_length=1, max_length=3500)],
    kind: Annotated[Literal["conversation", "task"], Form()] = "conversation",
    to: Annotated[EmailStr | None, Form()] = None,
    cc: Annotated[list[EmailStr] | None, Form(max_length=ticket_emails.MAX_CC)] = None,
    files: Annotated[list[UploadFile] | None, File(max_length=ticket_emails.MAX_FILES)] = None,
) -> dict[str, Any]:
    """Email the other side of the conversation, and put the message on the ticket.

    `kind` "task" marks the onboarding task done with the message. `to` counts only
    when AskMiraa does not know who the other side is.
    """
    return await ticket_emails.send(
        session,
        user,
        ticket_id,
        message=message,
        to=str(to) if to else None,
        cc=[str(address) for address in cc or []],
        files=[
            (file.filename, await uploads.read_file(file, session, user.tenant_id))
            for file in files or []
        ],
        finish=kind == "task",
        request=request,
    )


@router.post("/helpdesk/tickets/{ticket_id}/emails/{email_id}/send")
async def resend_helpdesk_ticket_email(
    ticket_id: str, email_id: uuid.UUID, user: CurrentUser, session: DbSession, request: Request
) -> dict[str, Any]:
    """Send an email that did not go."""
    return await ticket_emails.send_again(session, user, ticket_id, email_id, request=request)


@router.get("/helpdesk/tickets/{ticket_id}/emails/{email_id}/files/{index}")
async def helpdesk_ticket_email_file(
    ticket_id: str,
    email_id: uuid.UUID,
    index: int,
    user: CurrentUser,
    session: DbSession,
    request: Request,
) -> Response:
    name, mime, data = await ticket_emails.download(
        session, user, ticket_id, email_id, index, request=request
    )
    return Response(
        content=data,
        media_type=mime,
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
