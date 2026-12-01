"""Insurance cards on an employee's record (the ESIC & insurance tab).

**HR and admins fill these in; the person reads them.** An employee sees and
downloads their own cards and nobody else's, and changes none of them. A
manager has no special view.

**There is one ESIC number**, `employees.esi_number`, which payroll and the
ESIC return read. An ESIC card here is that card's file and dates, so it needs
a file; any other card needs its number or its file.

**A card and its file are saved together.** The new file is stored before the
row, and removed again if the row does not commit. A replaced or removed file
is deleted only after the commit, when nothing points at it any more. The type
is read from the file's own bytes.

The audit row names the fields that changed, never the card's numbers: it
cannot be deleted later, and more people read it than read the record.
"""

from __future__ import annotations

import contextlib
import re
import uuid
from collections.abc import Sequence
from datetime import date

from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions
from app.core.deps import tenant_scoped
from app.models.audit import AuditAction
from app.models.employee import Employee
from app.models.employee_insurance import EmployeeInsuranceCard, InsuranceCardKind
from app.models.user import User
from app.schemas.employee_insurance import (
    CARD_KIND_LABELS,
    InsuranceCardRead,
    InsuranceCardWrite,
)
from app.services import audit, uploads
from app.services.storage import StorageError, get_storage

__all__ = ["add_card", "card_file", "delete_card", "list_cards", "update_card"]

_EXTENSIONS = {"application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg"}
_DETAILS = tuple(InsuranceCardWrite.model_fields)
_HR_ONLY = "Only HR and admins can change insurance cards."


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="That insurance card was not found."
    )


async def _employee(
    session: AsyncSession, user: User, employee_id: uuid.UUID, *, lock: bool = False
) -> Employee:
    stmt = select(Employee).where(Employee.id == employee_id)
    if lock:
        # One change to a person's cards at a time, so two saves of the same
        # card cannot both pass the duplicate check.
        stmt = stmt.with_for_update(of=Employee)
    employee = await session.scalar(tenant_scoped(stmt, Employee, user))
    if employee is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")
    return employee


async def _cards(
    session: AsyncSession, user: User, employee_id: uuid.UUID
) -> Sequence[EmployeeInsuranceCard]:
    return (
        await session.scalars(
            tenant_scoped(
                select(EmployeeInsuranceCard)
                .where(EmployeeInsuranceCard.employee_id == employee_id)
                .order_by(EmployeeInsuranceCard.created_at, EmployeeInsuranceCard.id),
                EmployeeInsuranceCard,
                user,
            )
        )
    ).all()


async def _card(
    session: AsyncSession, user: User, employee_id: uuid.UUID, card_id: uuid.UUID
) -> EmployeeInsuranceCard:
    card = await session.scalar(
        tenant_scoped(
            select(EmployeeInsuranceCard).where(
                EmployeeInsuranceCard.id == card_id,
                EmployeeInsuranceCard.employee_id == employee_id,
            ),
            EmployeeInsuranceCard,
            user,
        )
    )
    if card is None:
        raise _not_found()
    return card


async def _today(session: AsyncSession, user: User) -> date:
    from app.services.attendance.service import local_today

    return await local_today(session, user)


def _read(card: EmployeeInsuranceCard, today: date) -> InsuranceCardRead:
    kind = InsuranceCardKind(card.kind)
    return InsuranceCardRead(
        id=card.id,
        employee_id=card.employee_id,
        kind=kind,
        kind_label=CARD_KIND_LABELS[kind],
        insurer=card.insurer,
        policy_number=card.policy_number,
        card_number=card.card_number,
        member_name=card.member_name,
        sum_insured=card.sum_insured,
        valid_from=card.valid_from,
        valid_until=card.valid_until,
        is_expired=card.valid_until is not None and card.valid_until < today,
        remarks=card.remarks,
        has_file=card.file_key is not None,
        file_mime_type=card.file_mime_type,
        file_size_bytes=card.file_size_bytes,
        created_at=card.created_at,
        updated_at=card.updated_at,
    )


def _check_usable(details: InsuranceCardWrite, *, has_file: bool) -> None:
    if has_file:
        return
    if details.kind is InsuranceCardKind.ESIC:
        problem = "Attach the ESIC card. The ESIC number itself is saved above the cards."
    elif not details.card_number:
        problem = "Enter the card number, or attach the card."
    else:
        return
    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=problem)


def _same(value: str | None) -> str:
    """A number or name as it is compared: spaces, punctuation and case aside."""
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


async def _check_duplicate(
    session: AsyncSession,
    user: User,
    employee: Employee,
    details: InsuranceCardWrite,
    *,
    ignoring: uuid.UUID | None = None,
) -> None:
    """The same card twice. A renewed card, with new dates, is a different card."""
    if not details.card_number:
        return
    for other in await _cards(session, user, employee.id):
        if (
            other.id != ignoring
            and other.kind == details.kind.value
            and _same(other.card_number) == _same(details.card_number)
            and _same(other.policy_number) == _same(details.policy_number)
            and (other.member_name or "").casefold() == (details.member_name or "").casefold()
            and other.valid_from == details.valid_from
            and other.valid_until == details.valid_until
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This card is already on the record. Edit that one instead.",
            )


async def _store(
    session: AsyncSession, user: User, data: bytes
) -> tuple[str, uploads.AcceptedFile]:
    accepted = await uploads.accept_for_tenant(session, user.tenant_id, data)
    storage = get_storage()
    key = storage.new_key(user.tenant_id, "insurance", accepted.kind.extension)
    try:
        await storage.put(key, accepted.data)
    except StorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    return key, accepted


async def _discard(key: str | None) -> None:
    if key:
        with contextlib.suppress(StorageError):
            await get_storage().delete(key)


def _fill(card: EmployeeInsuranceCard, details: InsuranceCardWrite) -> list[str]:
    """Copy the details onto the row. Returns which of them changed."""
    changed = []
    for name in _DETAILS:
        value = getattr(details, name)
        if isinstance(value, InsuranceCardKind):
            value = value.value
        if getattr(card, name) != value:
            setattr(card, name, value)
            changed.append(name)
    return changed


def _attach(card: EmployeeInsuranceCard, key: str, accepted: uploads.AcceptedFile) -> None:
    card.file_key = key
    card.file_mime_type = accepted.kind.mime_type
    card.file_size_bytes = accepted.size


# ═══════════════════════════════════════════════════════════════════════════
# Reads: the person and HR
# ═══════════════════════════════════════════════════════════════════════════


async def list_cards(
    session: AsyncSession, user: User, employee_id: uuid.UUID
) -> list[InsuranceCardRead]:
    permissions.require_self_or_hr(
        user, employee_id, detail="Only the person and HR can see these insurance cards."
    )
    await _employee(session, user, employee_id)
    today = await _today(session, user)
    return [_read(card, today) for card in await _cards(session, user, employee_id)]


async def card_file(
    session: AsyncSession,
    user: User,
    employee_id: uuid.UUID,
    card_id: uuid.UUID,
    *,
    request: Request | None = None,
) -> tuple[str, str, bytes]:
    """The card's file: its download name, type and bytes. Every copy is audited."""
    permissions.require_self_or_hr(
        user, employee_id, detail="Only the person and HR can see these insurance cards."
    )
    employee = await _employee(session, user, employee_id)
    card = await _card(session, user, employee_id, card_id)
    if card.file_key is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="No file is attached to this card."
        )
    try:
        data = await get_storage().get(card.file_key)
    except StorageError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if data is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The stored file for this card is missing. Ask HR to upload it again.",
        )

    label = CARD_KIND_LABELS[InsuranceCardKind(card.kind)]
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        actor=user,
        action=AuditAction.EXPORT,
        entity_type="employee_insurance_card",
        entity_id=card.id,
        summary=f"Opened the file of an insurance card on {employee.employee_code}'s record",
        request=request,
    )
    mime = card.file_mime_type or "application/octet-stream"
    stem = re.sub(
        r"[^A-Za-z0-9 ._\-]+", "_", " ".join(filter(None, [employee.employee_code, label]))
    )
    await session.commit()
    return f"{stem[:80]}{_EXTENSIONS.get(mime, '')}", mime, data


# ═══════════════════════════════════════════════════════════════════════════
# Changes: HR and admins
# ═══════════════════════════════════════════════════════════════════════════


async def add_card(
    session: AsyncSession,
    user: User,
    employee_id: uuid.UUID,
    details: InsuranceCardWrite,
    *,
    file: bytes | None = None,
    request: Request | None = None,
) -> InsuranceCardRead:
    permissions.require_hr(user, detail=_HR_ONLY)
    _check_usable(details, has_file=file is not None)
    employee = await _employee(session, user, employee_id, lock=True)
    await _check_duplicate(session, user, employee, details)
    today = await _today(session, user)

    stored = await _store(session, user, file) if file is not None else None
    try:
        card = EmployeeInsuranceCard(
            tenant_id=user.tenant_id, employee_id=employee.id, added_by_user_id=user.id
        )
        _fill(card, details)
        if stored:
            _attach(card, *stored)
        session.add(card)
        await session.flush()
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            actor=user,
            action=AuditAction.CREATE,
            entity_type="employee_insurance_card",
            entity_id=card.id,
            changes={
                "employee_code": employee.employee_code,
                "kind": card.kind,
                "fields": [name for name in _DETAILS if getattr(card, name) is not None],
                "file": stored is not None,
                **(stored[1].sizes if stored else {}),
            },
            summary=f"Added an insurance card to {employee.employee_code}'s record",
            request=request,
        )
        await session.commit()
    except BaseException:
        await _discard(stored[0] if stored else None)
        raise
    await session.refresh(card)
    return _read(card, today)


async def update_card(
    session: AsyncSession,
    user: User,
    employee_id: uuid.UUID,
    card_id: uuid.UUID,
    details: InsuranceCardWrite,
    *,
    file: bytes | None = None,
    remove_file: bool = False,
    request: Request | None = None,
) -> InsuranceCardRead:
    """Replace a card's details. Its file stays unless a new one comes, or it is removed."""
    permissions.require_hr(user, detail=_HR_ONLY)
    employee = await _employee(session, user, employee_id, lock=True)
    card = await _card(session, user, employee_id, card_id)
    keeps = card.file_key is not None and not remove_file
    _check_usable(details, has_file=file is not None or keeps)
    await _check_duplicate(session, user, employee, details, ignoring=card.id)
    today = await _today(session, user)

    previous = card.file_key
    stored = await _store(session, user, file) if file is not None else None
    try:
        changed = _fill(card, details)
        file_change = None
        if stored:
            _attach(card, *stored)
            file_change = "replaced" if previous else "added"
        elif remove_file and previous:
            card.file_key = card.file_mime_type = card.file_size_bytes = None
            file_change = "removed"
        if changed or file_change:
            await audit.record(
                session,
                tenant_id=user.tenant_id,
                actor=user,
                action=AuditAction.UPDATE,
                entity_type="employee_insurance_card",
                entity_id=card.id,
                changes={
                    "employee_code": employee.employee_code,
                    "kind": card.kind,
                    "fields": changed,
                    **({"file": file_change} if file_change else {}),
                    **(stored[1].sizes if stored else {}),
                },
                summary=f"Changed an insurance card on {employee.employee_code}'s record",
                request=request,
            )
        await session.commit()
    except BaseException:
        await _discard(stored[0] if stored else None)
        raise
    if file_change in {"replaced", "removed"}:
        await _discard(previous)
    await session.refresh(card)
    return _read(card, today)


async def delete_card(
    session: AsyncSession,
    user: User,
    employee_id: uuid.UUID,
    card_id: uuid.UUID,
    *,
    request: Request | None = None,
) -> None:
    permissions.require_hr(user, detail=_HR_ONLY)
    employee = await _employee(session, user, employee_id, lock=True)
    card = await _card(session, user, employee_id, card_id)
    key = card.file_key
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        actor=user,
        action=AuditAction.DELETE,
        entity_type="employee_insurance_card",
        entity_id=card.id,
        changes={
            "employee_code": employee.employee_code,
            "kind": card.kind,
            "file": key is not None,
        },
        summary=f"Deleted an insurance card from {employee.employee_code}'s record",
        request=request,
    )
    await session.delete(card)
    await session.commit()
    await _discard(key)
