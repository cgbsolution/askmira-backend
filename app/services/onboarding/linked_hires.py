"""Candidates hired in the linked interview tool (AnytimeHire), waiting to be added as joiners.

With AnytimeHire linked, recruiting happens there and a candidate is marked
Hired there. HR then adds them here — the one place people are added — from a
list of those hires, with what AnytimeHire knows already filled in: name,
email, phone, the job's title, its department and location (matched to this
workspace's own by name). Someone already in the directory, by email, is not
listed again.

Only HR is answered (AnytimeHire gives contact details to AskMiraa's admins
only); the list is asked for live, as the person, and kept nowhere.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions
from app.core.deps import tenant_scoped
from app.models.employee import Employee
from app.models.org import Department, Location
from app.models.tenant import Tenant
from app.models.user import User
from app.services.products import client as product_client
from app.services.products import data as products
from app.services.products.catalogue import PRODUCTS

__all__ = ["list_hires", "search_candidates"]

PRODUCT = "interview"
BRAND = PRODUCTS[PRODUCT].brand


def _match(names: dict[str, str], wanted: Any) -> str | None:
    key = str(wanted or "").strip().lower()
    return names.get(key) if key else None


async def list_hires(session: AsyncSession, user: User) -> dict[str, Any]:
    if not permissions.is_hr(user):
        raise permissions.forbidden("Hired candidates are added as joiners by HR.")
    tenant = await session.get(Tenant, user.tenant_id)
    if not (tenant and (tenant.linked_products or {}).get(PRODUCT)):
        return {"linked": False, "brand": BRAND, "hires": []}
    try:
        answer = await products.ask(session, user, PRODUCT, "hires", {"limit": 200})
    except products.ProductUnavailableError as exc:
        return {"linked": True, "brand": BRAND, "hires": [], "error": str(exc)}

    known = {
        str(email).lower()
        for email in (
            await session.scalars(
                tenant_scoped(select(func.lower(Employee.work_email)), Employee, user)
            )
        ).all()
        if email
    } | {
        str(email).lower()
        for email in (
            await session.scalars(tenant_scoped(select(func.lower(User.email)), User, user))
        ).all()
        if email
    }
    departments = {
        name.strip().lower(): str(id_)
        for id_, name in (
            await session.execute(
                tenant_scoped(select(Department.id, Department.name), Department, user)
            )
        ).all()
        if name
    }
    locations = {
        name.strip().lower(): str(id_)
        for id_, name in (
            await session.execute(tenant_scoped(select(Location.id, Location.name), Location, user))
        ).all()
        if name
    }

    hires = []
    for hire in answer.get("hires") or []:
        if not isinstance(hire, dict):
            continue
        email = str(hire.get("email") or "").strip().lower()
        if not email or email in known:
            continue
        name = str(hire.get("name") or "").strip()
        first, _, last = name.partition(" ")
        hires.append(
            {
                "ref": str(hire.get("ref") or ""),
                "name": name,
                "first_name": first,
                "last_name": last.strip(),
                "email": email,
                "phone": str(hire.get("phone") or "").strip() or None,
                "job": hire.get("job"),
                "department": hire.get("department"),
                "department_id": _match(departments, hire.get("department")),
                "location": hire.get("location"),
                "location_id": _match(locations, hire.get("location")),
                "applied_at": hire.get("applied_at"),
            }
        )
    return {"linked": True, "brand": BRAND, "hires": hires}


async def _known_emails(session: AsyncSession, user: User) -> set[str]:
    employees = await session.scalars(
        tenant_scoped(select(func.lower(Employee.work_email)), Employee, user)
    )
    personal = await session.scalars(
        tenant_scoped(select(func.lower(Employee.personal_email)), Employee, user)
    )
    logins = await session.scalars(tenant_scoped(select(func.lower(User.email)), User, user))
    return {str(e) for e in [*employees.all(), *personal.all(), *logins.all()] if e}


async def search_candidates(session: AsyncSession, user: User, query: str) -> dict[str, Any]:
    """Candidates in AnytimeHire by Candidate ID (CAND-00042), name or email.

    For the Candidate ID box on the Add employee form: picking one fills the
    form with what AnytimeHire knows. Any candidate, not only those marked
    Hired. Asked live, as the person, and kept nowhere.
    """
    if not permissions.is_hr(user):
        raise permissions.forbidden("Candidates are added as joiners by HR.")
    term = " ".join((query or "").split())[:100]
    tenant = await session.get(Tenant, user.tenant_id)
    if not (tenant and (tenant.linked_products or {}).get(PRODUCT)):
        return {"linked": False, "brand": BRAND, "candidates": []}
    if len(term) < 2:
        return {"linked": True, "brand": BRAND, "candidates": []}
    notice = None
    try:
        answer = await products.ask(
            session, user, PRODUCT, "candidate_lookup", {"query": term, "limit": 20}
        )
        found_list = list(answer.get("candidates") or [])
    except products.ProductUnavailableError as exc:
        if not _before_candidate_ids(exc):
            return {"linked": True, "brand": BRAND, "candidates": [], "error": str(exc)}
        try:
            found_list = await _search_older_tool(session, user, term)
        except products.ProductUnavailableError as older:
            return {"linked": True, "brand": BRAND, "candidates": [], "error": str(older)}
        notice = OLDER_TOOL_NOTICE

    known = await _known_emails(session, user)
    departments = {
        name.strip().lower(): str(id_)
        for id_, name in (
            await session.execute(
                tenant_scoped(select(Department.id, Department.name), Department, user)
            )
        ).all()
        if name
    }
    locations = {
        name.strip().lower(): str(id_)
        for id_, name in (
            await session.execute(tenant_scoped(select(Location.id, Location.name), Location, user))
        ).all()
        if name
    }
    out = []
    for found in found_list:
        if not isinstance(found, dict):
            continue
        email = str(found.get("email") or "").strip().lower()
        name = str(found.get("name") or "").strip()
        first, _, last = name.partition(" ")
        out.append(
            {
                "ref": str(found.get("ref") or ""),
                "candidate_id": found.get("candidate_id"),
                "name": name,
                "first_name": first,
                "last_name": last.strip(),
                "email": email,
                "phone": str(found.get("phone") or "").strip() or None,
                "job": found.get("job"),
                "status": found.get("status"),
                "department": found.get("department"),
                "department_id": _match(departments, found.get("department")),
                "location": found.get("location"),
                "location_id": _match(locations, found.get("location")),
                "applied_at": found.get("applied_at"),
                "in_directory": bool(email) and email in known,
            }
        )
    return {"linked": True, "brand": BRAND, "candidates": out, "notice": notice}


OLDER_TOOL_NOTICE = (
    "Candidate IDs show here once AnytimeHire is updated. Until then, search by name "
    "(or by email, for candidates marked Hired)."
)


def _before_candidate_ids(exc: products.ProductUnavailableError) -> bool:
    """AnytimeHire answered, but runs a version without the Candidate ID lookup."""
    cause = exc.__cause__
    return (
        exc.status == 422
        and isinstance(cause, product_client.ProductError)
        and "unknown query" in (cause.detail or "").lower()
    )


async def _search_older_tool(session: AsyncSession, user: User, term: str) -> list[dict[str, Any]]:
    """What an AnytimeHire from before Candidate IDs can answer for the same search.

    Its hires (HR only) carry contact details, so they are matched here by name or
    email; its candidate list finds anyone else by name or job, without contact
    details. The hires' answer decides: when it fails, so does the search.
    """
    needle = term.lower()
    hires = await products.ask(session, user, PRODUCT, "hires", {"limit": 200})
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for hire in hires.get("hires") or []:
        if not isinstance(hire, dict):
            continue
        name = str(hire.get("name") or "")
        email = str(hire.get("email") or "")
        seen.add((name.strip().lower(), str(hire.get("job_ref") or "")))
        if needle in name.lower() or needle in email.lower():
            found.append({**hire, "status": hire.get("status") or "Hired", "candidate_id": None})
    try:
        others = await products.ask(
            session, user, PRODUCT, "candidates", {"query": term, "limit": 20}
        )
    except products.ProductUnavailableError:
        others = {}
    for other in others.get("candidates") or []:
        if not isinstance(other, dict):
            continue
        name = str(other.get("name") or "").strip()
        if not name or (name.lower(), str(other.get("job_ref") or "")) in seen:
            continue
        found.append(
            {
                "ref": "",
                "candidate_id": other.get("candidate_id"),
                "name": name,
                "job": other.get("job"),
                "status": other.get("status"),
                "applied_at": other.get("applied_at"),
            }
        )
    return found[:20]
