"""The ESIC & insurance tab, against a real database.

HR and admins save the ESIC number and the insurance cards; the person sees
and downloads their own and changes nothing; nobody else sees them.
"""

from __future__ import annotations

import io
import json
from collections.abc import AsyncGenerator
from datetime import date
from pathlib import Path

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import create_access_token
from app.db.session import get_session
from app.main import app
from app.models.audit import AuditLog
from app.models.employee import Employee, EmploymentStatus, ProfileChangeRequest
from app.models.employee_insurance import EmployeeInsuranceCard
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from tests.integration.conftest import requires_db

pytestmark = requires_db

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00"
    b"\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7"
    b"5\x81\x84\x00\x00\x00\x00IEND\xaeB`\x82"
)
PDF = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n"
CARD = {
    "kind": "health",
    "insurer": "Star Health",
    "policy_number": "P/161100/01/2026/001234",
    "card_number": "STAR-99887766",
    "sum_insured": "500000",
    "valid_from": "2026-04-01",
    "valid_until": "2027-03-31",
}


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "store"
    monkeypatch.setattr(settings, "FILE_STORAGE_ROOT", str(root))
    return root


@pytest.fixture
async def client(session: AsyncSession) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def override() -> AsyncGenerator[AsyncSession, None]:
        yield session

    app.dependency_overrides[get_session] = override
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            yield c
    finally:
        app.dependency_overrides.clear()


def _auth(user: User) -> dict[str, str]:
    token = create_access_token(
        user_id=str(user.id), tenant_id=str(user.tenant_id), role=user.role.value
    )
    return {"Authorization": f"Bearer {token}"}


async def _person(session: AsyncSession, tenant: Tenant, code: str, **extra) -> Employee:
    person = Employee(
        tenant_id=tenant.id,
        employee_code=code,
        first_name=code.title(),
        work_email=f"{code.lower()}@{tenant.slug}.test",
        **extra,
    )
    session.add(person)
    await session.commit()
    await session.refresh(person)
    return person


async def _login(
    session: AsyncSession, tenant: Tenant, employee: Employee | None, role: UserRole, tag: str
) -> dict[str, str]:
    user = User(
        tenant_id=tenant.id,
        email=f"{tag}@{tenant.slug}.test",
        password_hash="x",
        full_name=tag,
        role=role,
        is_active=True,
        employee_id=employee.id if employee else None,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return _auth(user)


def _url(employee: Employee, *parts: object) -> str:
    return "/".join(["/api/v1/employees", str(employee.id), "insurance-cards", *map(str, parts)])


def _stored(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()]


async def _set_esic(client, headers, employee, number):
    return await client.put(
        f"/api/v1/employees/{employee.id}/profile",
        headers=headers,
        json={"change": {"section": "statutory", "data": {"esi_number": number}}},
    )


# ═══════════════════════════════════════════════════════════════════════════
# Cards
# ═══════════════════════════════════════════════════════════════════════════


async def test_hr_saves_a_card_and_the_person_reads_and_downloads_it(
    client, session, tenant, hr_user, employee, store
) -> None:
    hr = _auth(hr_user)
    me = await _login(session, tenant, employee, UserRole.EMPLOYEE, "me")

    added = await client.post(
        _url(employee),
        headers=hr,
        data={**CARD, "member_name": "Meera Iyer", "remarks": "Cashless at network hospitals"},
        files={"file": ("card.pdf", PDF, "application/pdf")},
    )
    assert added.status_code == 201, added.text
    card = added.json()
    assert card["kind_label"] == "Health insurance"
    assert card["sum_insured"] == "500000.00" or card["sum_insured"] == "500000"
    assert (card["valid_from"], card["valid_until"]) == ("2026-04-01", "2027-03-31")
    assert card["has_file"] is True and card["file_mime_type"] == "application/pdf"
    assert "file_key" not in card
    assert len(_stored(store)) == 1

    listed = await client.get(_url(employee), headers=me)
    assert listed.status_code == 200, listed.text
    (own,) = listed.json()
    for key, value in CARD.items():
        if key != "sum_insured":
            assert own[key] == value, key
    assert own["member_name"] == "Meera Iyer"

    file = await client.get(_url(employee, card["id"], "file"), headers=me)
    assert file.status_code == 200
    assert file.headers["content-type"] == "application/pdf"
    assert ".pdf" in file.headers["content-disposition"]
    assert file.content.startswith(b"%PDF")

    # The audit trail says what happened and never holds a card's numbers.
    rows = (
        await session.scalars(
            select(AuditLog).where(AuditLog.entity_type == "employee_insurance_card")
        )
    ).all()
    assert sorted(row.action.value for row in rows) == ["create", "export"]
    for row in rows:
        kept = f"{row.summary} {json.dumps(row.changes)}"
        assert CARD["card_number"] not in kept and CARD["policy_number"] not in kept


async def test_only_hr_and_the_person_see_cards_and_only_hr_changes_them(
    client, session, tenant, other_tenant, hr_user, employee, store
) -> None:
    hr = _auth(hr_user)
    sub_admin = await _login(session, tenant, None, UserRole.SUB_ADMIN, "sub")
    me = await _login(session, tenant, employee, UserRole.EMPLOYEE, "me")
    manager = await _person(session, tenant, "BOSS1")
    employee.manager_id = manager.id
    await session.commit()
    boss = await _login(session, tenant, manager, UserRole.EMPLOYEE, "boss")
    outsider = await _login(session, other_tenant, None, UserRole.ADMIN, "outsider")

    # A sub-admin is HR too.
    added = await client.post(
        _url(employee), headers=sub_admin, data=CARD, files={"file": ("c.png", PNG, "image/png")}
    )
    assert added.status_code == 201, added.text
    card_id = added.json()["id"]

    # The person changes nothing, on their own record either.
    assert (await client.post(_url(employee), headers=me, data=CARD)).status_code == 403
    put = await client.put(_url(employee, card_id), headers=me, data=CARD)
    assert put.status_code == 403
    assert (await client.delete(_url(employee, card_id), headers=me)).status_code == 403

    # Their manager sees nothing; another workspace cannot tell it exists.
    assert (await client.get(_url(employee), headers=boss)).status_code == 403
    assert (await client.get(_url(employee, card_id, "file"), headers=boss)).status_code == 403
    assert (await client.get(_url(employee), headers=outsider)).status_code == 404
    assert (await client.get(_url(employee, card_id, "file"), headers=outsider)).status_code == 404
    assert (await client.post(_url(employee), headers=outsider, data=CARD)).status_code == 404
    assert (await client.delete(_url(employee, card_id), headers=outsider)).status_code == 404

    # A card is reached only through the person it belongs to.
    assert (await client.get(_url(manager, card_id, "file"), headers=hr)).status_code == 404
    assert (await client.delete(_url(manager, card_id), headers=hr)).status_code == 404
    assert (await client.get(_url(manager, card_id, "file"), headers=boss)).status_code == 404

    assert (await client.get(_url(employee), headers=hr)).json()[0]["id"] == card_id
    assert len(_stored(store)) == 1


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"kind": "dental"}, "kind"),
        ({"insurer": ""}, "Enter the insurer."),
        ({"insurer": "   "}, "Enter the insurer."),
        ({"card_number": ""}, "Enter the card number, or attach the card."),
        ({"card_number": "abc@#$"}, "use letters and digits"),
        ({"policy_number": "-"}, "use letters and digits"),
        ({"card_number": "9" * 65}, "64"),
        ({"sum_insured": "five lakh"}, "sum_insured"),
        ({"sum_insured": "0"}, "greater than 0"),
        ({"sum_insured": "-500"}, "greater than 0"),
        ({"sum_insured": "1.234"}, "decimal"),
        ({"sum_insured": "9" * 15}, "sum_insured"),
        ({"sum_insured": "NaN"}, "sum_insured"),
        ({"valid_from": "soon"}, "valid_from"),
        ({"valid_until": "2026-03-31"}, "cannot expire before it starts"),
        ({"remarks": "x" * 501}, "500"),
    ],
)
async def test_a_card_that_makes_no_sense_is_refused_in_plain_words(
    client, session, hr_user, employee, changes, message
) -> None:
    response = await client.post(_url(employee), headers=_auth(hr_user), data={**CARD, **changes})
    assert response.status_code == 422, response.text
    assert message in response.json()["detail"]
    assert "Value error" not in response.json()["detail"]
    assert (await session.scalars(select(EmployeeInsuranceCard))).first() is None


async def test_a_card_needs_its_number_or_its_file(client, hr_user, employee) -> None:
    hr = _auth(hr_user)
    file_only = {"kind": "accident", "insurer": "New India", "sum_insured": ""}
    assert (await client.post(_url(employee), headers=hr, data=file_only)).status_code == 422
    added = await client.post(
        _url(employee), headers=hr, data=file_only, files={"file": ("c.png", PNG, "image/png")}
    )
    assert added.status_code == 201, added.text
    assert added.json()["sum_insured"] is None

    # Removing the only thing on the card that says what it is.
    emptied = await client.put(
        _url(employee, added.json()["id"]), headers=hr, data={**file_only, "remove_file": "true"}
    )
    assert emptied.status_code == 422
    (card,) = (await client.get(_url(employee), headers=hr)).json()
    assert card["has_file"] is True


async def test_an_esic_card_is_a_file_and_never_a_second_number(client, hr_user, employee) -> None:
    hr = _auth(hr_user)
    png = {"file": ("esic.png", PNG, "image/png")}

    missing = await client.post(_url(employee), headers=hr, data={"kind": "esic"})
    assert missing.status_code == 422
    assert "Attach the ESIC card" in missing.json()["detail"]

    numbered = await client.post(
        _url(employee), headers=hr, data={"kind": "esic", "card_number": "3112345678"}, files=png
    )
    assert numbered.status_code == 422
    assert "uses the ESIC number on the record" in numbered.json()["detail"]

    added = await client.post(_url(employee), headers=hr, data={"kind": "esic"}, files=png)
    assert added.status_code == 201, added.text
    assert added.json()["kind_label"] == "ESIC card"
    assert added.json()["card_number"] is None


async def test_a_file_that_is_not_a_card_is_refused_and_nothing_is_kept(
    client, session, tenant, hr_user, employee, store
) -> None:
    hr = _auth(hr_user)
    for name, data, mime in (
        ("card.pdf", b"MZ\x90\x00 this is a program", "application/pdf"),
        ("card.png", b"", "image/png"),
        ("card.html", b"<html><script>alert(1)</script></html>", "text/html"),
    ):
        refused = await client.post(
            _url(employee), headers=hr, data=CARD, files={"file": (name, data, mime)}
        )
        assert refused.status_code == 415, (name, refused.text)

    tenant.settings = {**tenant.settings, "max_upload_mb": 1}
    await session.commit()
    big = await client.post(
        _url(employee),
        headers=hr,
        data=CARD,
        files={"file": ("card.pdf", PDF + b"0" * (1024 * 1024), "application/pdf")},
    )
    assert big.status_code == 413, big.text

    assert (await client.get(_url(employee), headers=hr)).json() == []
    assert _stored(store) == []


async def test_editing_keeps_replaces_or_removes_the_file(
    client, session, hr_user, employee, store
) -> None:
    hr = _auth(hr_user)
    added = await client.post(
        _url(employee), headers=hr, data=CARD, files={"file": ("c.png", PNG, "image/png")}
    )
    url = _url(employee, added.json()["id"])
    (first,) = _stored(store)

    # Details only: the file stays, and a field left out is cleared.
    kept = await client.put(
        url, headers=hr, data={"kind": "health", "insurer": "HDFC ERGO", "card_number": "H-1"}
    )
    assert kept.status_code == 200, kept.text
    assert kept.json()["insurer"] == "HDFC ERGO"
    assert kept.json()["policy_number"] is None and kept.json()["sum_insured"] is None
    assert kept.json()["has_file"] is True
    assert _stored(store) == [first]

    replaced = await client.put(
        url, headers=hr, data=CARD, files={"file": ("c.pdf", PDF, "application/pdf")}
    )
    assert replaced.json()["file_mime_type"] == "application/pdf"
    (second,) = _stored(store)
    assert second != first

    removed = await client.put(url, headers=hr, data={**CARD, "remove_file": "true"})
    assert removed.status_code == 200, removed.text
    assert removed.json()["has_file"] is False
    assert _stored(store) == []
    assert (await client.get(f"{url}/file", headers=hr)).status_code == 404

    # Saving the same thing again changes nothing, so it leaves no audit row.
    before = len((await session.scalars(select(AuditLog))).all())
    assert (await client.put(url, headers=hr, data=CARD)).status_code == 200
    assert len((await session.scalars(select(AuditLog))).all()) == before


async def test_deleting_a_card_deletes_its_file(client, session, hr_user, employee, store) -> None:
    hr = _auth(hr_user)
    added = await client.post(
        _url(employee), headers=hr, data=CARD, files={"file": ("c.png", PNG, "image/png")}
    )
    url = _url(employee, added.json()["id"])
    assert (await client.delete(url, headers=hr)).status_code == 204
    assert (await client.get(_url(employee), headers=hr)).json() == []
    assert _stored(store) == []
    assert (await client.delete(url, headers=hr)).status_code == 404
    deleted = await session.scalar(
        select(AuditLog).where(
            AuditLog.entity_type == "employee_insurance_card", AuditLog.summary.like("Deleted%")
        )
    )
    assert deleted is not None


async def test_the_same_card_twice_is_refused_but_a_renewal_or_family_card_is_not(
    client, hr_user, employee
) -> None:
    hr = _auth(hr_user)
    first = await client.post(_url(employee), headers=hr, data=CARD)
    assert first.status_code == 201, first.text

    again = await client.post(
        _url(employee), headers=hr, data={**CARD, "card_number": "star 99887766"}
    )
    assert again.status_code == 409
    assert "already on the record" in again.json()["detail"]

    renewed = {**CARD, "valid_from": "2027-04-01", "valid_until": "2028-03-31"}
    assert (await client.post(_url(employee), headers=hr, data=renewed)).status_code == 201
    spouse = {**CARD, "member_name": "Meera Iyer"}
    other = await client.post(_url(employee), headers=hr, data=spouse)
    assert other.status_code == 201

    # Editing a card is not a clash with itself, but is with another.
    url = _url(employee, other.json()["id"])
    assert (await client.put(url, headers=hr, data=spouse)).status_code == 200
    assert (await client.put(url, headers=hr, data=CARD)).status_code == 409


async def test_a_card_past_its_last_day_is_expired(client, hr_user, employee, monkeypatch) -> None:
    from app.services.attendance import service as attendance

    async def today(*_args, **_kwargs) -> date:
        return date(2027, 3, 31)

    monkeypatch.setattr(attendance, "local_today", today)
    hr = _auth(hr_user)
    last_day = await client.post(_url(employee), headers=hr, data=CARD)
    assert last_day.json()["is_expired"] is False
    over = await client.post(
        _url(employee),
        headers=hr,
        data={**CARD, "card_number": "OLD-1", "valid_until": "2027-03-30"},
    )
    assert over.json()["is_expired"] is True


# ═══════════════════════════════════════════════════════════════════════════
# The ESIC number
# ═══════════════════════════════════════════════════════════════════════════


async def test_hr_fills_in_the_esic_number_and_the_person_cannot_ask_to_change_it(
    client, session, tenant, hr_user, employee
) -> None:
    hr = _auth(hr_user)
    me = await _login(session, tenant, employee, UserRole.EMPLOYEE, "me")
    employee.uan = "100234223910"
    await session.commit()

    for bad in ("12345", "ABCDEFGHIJ", "12345678901"):
        assert (await _set_esic(client, hr, employee, bad)).status_code == 422
    saved = await _set_esic(client, hr, employee, "3112345678")
    assert saved.status_code == 200, saved.text
    # Only the ESIC number changes; the other identifiers stay as they were.
    assert saved.json()["statutory"]["uan"] == "100234223910"
    mine = await client.get("/api/v1/employees/me/profile", headers=me)
    assert mine.json()["statutory"]["esi_number"] == "3112345678"

    assert (await _set_esic(client, me, employee, "3112345679")).status_code == 403

    async def ask(data):
        return await client.post(
            "/api/v1/employees/me/change-requests",
            headers=me,
            json={"change": {"section": "statutory", "data": data}, "reason": "Typing error"},
        )

    for data in (
        {"esi_number": "3112345679"},
        {"esi_number": None},
        {"pan": "ABCPV1234F", "esi_number": "3112345679"},
    ):
        refused = await ask(data)
        assert refused.status_code == 422, refused.text
        assert "filled in by HR" in refused.json()["detail"]
    assert (await session.scalars(select(ProfileChangeRequest))).first() is None

    # The other identifiers still go to HR, even from a form that sends the
    # ESIC number back as it is.
    allowed = await ask({"pan": "ABCPV1234F", "esi_number": "3112345678"})
    assert allowed.status_code == 201, allowed.text

    cleared = await _set_esic(client, hr, employee, None)
    assert cleared.status_code == 200
    assert cleared.json()["statutory"]["esi_number"] is None


async def test_two_current_people_cannot_share_an_esic_number(
    client, session, tenant, other_tenant, hr_user, employee
) -> None:
    hr = _auth(hr_user)
    # Kept with spaces around it, as an import can leave it.
    asha = await _person(session, tenant, "ASHA1", esi_number=" 3112345678 ")
    await _person(session, other_tenant, "ELSE1", esi_number="3112345699")

    clash = await _set_esic(client, hr, employee, "3112345678")
    assert clash.status_code == 409
    assert "ASHA1" in clash.json()["detail"]

    # Another workspace's number is not a clash, nor is saving your own again.
    assert (await _set_esic(client, hr, employee, "3112345699")).status_code == 200
    assert (await _set_esic(client, hr, employee, "3112345699")).status_code == 200

    # Somebody who left and came back has one number on two records.
    asha.status = EmploymentStatus.EXITED
    await session.commit()
    assert (await _set_esic(client, hr, employee, "3112345678")).status_code == 200


async def test_the_employee_export_lists_every_card(client, session, hr_user, employee) -> None:
    hr = _auth(hr_user)
    employee.esi_number = "3112345678"
    await session.commit()
    await client.post(_url(employee), headers=hr, data=CARD)
    esic = await client.post(
        _url(employee),
        headers=hr,
        data={"kind": "esic"},
        files={"file": ("esic.png", PNG, "image/png")},
    )
    assert esic.status_code == 201, esic.text

    response = await client.post("/api/v1/employees/export", json={}, headers=hr)
    assert response.status_code == 200, response.text
    sheet = load_workbook(io.BytesIO(response.content)).active
    header, *rows = list(sheet.iter_rows(values_only=True))
    row = next(
        dict(zip(header, values, strict=True))
        for values in rows
        if employee.employee_code in values
    )
    assert row["Insurance card 1 - Type"] == "Health insurance"
    assert row["Insurance card 1 - Card number"] == "STAR-99887766"
    assert row["Insurance card 1 - Sum insured"] == 500000
    assert row["Insurance card 1 - Card attached"] == "No"
    assert row["Insurance card 2 - Type"] == "ESIC card"
    assert row["Insurance card 2 - Card number"] == "3112345678"
    assert row["Insurance card 2 - Card attached"] == "Yes"
