"""Joining forms, end to end against a real database.

1. The standard form is installed once, from CGB's joining form, and HR can
   edit it; a broken field list is refused with the reason.
2. HR sends it to an email with people copied; the email carries a link that
   opens without a login. Sending twice to the same person, to someone already
   in the directory, or as a non-HR person is refused.
3. The link shows the form, never earlier answers. Answers are checked as the
   record would check them (PAN, IFSC, PIN code, date of birth, a ticked
   declaration, required documents, file types), field by field.
4. Sent back: stored encrypted, the people copied and the sender get the
   answers by email (the joiner's own words cannot fill a placeholder), and
   the link closes.
5. HR reads it (audited), downloads a document, and the Add employee form is
   prefilled from it.
6. Adding the joiner copies the answers onto the record in one transaction —
   profile sections, PAN/UAN/ESI, the salary account, documents into the vault
   waiting for verification, the Candidate ID, their work week — and the form
   cannot be used twice.
7. Resend makes the old link dead; an expired, withdrawn or deleted form
   closes; another workspace cannot see any of it.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, time, timedelta

import pytest
from PIL import Image
from pypdf import PdfWriter
from sqlalchemy import func, select, text

from app.core.config import settings
from app.models import (
    AuditLog,
    Employee,
    EmployeeBankAccount,
    EmployeeDocument,
    EmployeeProfile,
    JoiningFormRequest,
    Shift,
    ShiftAssignment,
    UserRole,
)
from app.models.audit import AuditAction
from app.services.hiring import public_guard
from app.services.notifications import dispatch
from app.services.notifications.adapters import ChannelAdapter, DeliveryResult
from app.services.onboarding import rules
from tests.integration import platform_support
from tests.integration.conftest import requires_db
from tests.integration.platform_support import bearer, make_person

pytestmark = requires_db

client = platform_support.client

API = "/api/v1/onboarding"
PUBLIC = "/api/v1/public/joining-forms"


class Outbox(ChannelAdapter):
    def __init__(self) -> None:
        self.sent = []

    async def send(self, message):
        self.sent.append(message)
        return DeliveryResult(provider_message_id=f"test-{len(self.sent)}")


@pytest.fixture
def outbox(monkeypatch, tmp_path) -> Outbox:
    box = Outbox()

    async def adapter_for(_session, _tenant_id):
        return box, "test"

    monkeypatch.setattr(dispatch, "email_adapter_for", adapter_for)
    monkeypatch.setattr(settings, "WEB_APP_URL", "https://portal.test")
    monkeypatch.setattr(settings, "FILE_STORAGE_ROOT", str(tmp_path))
    public_guard.LIMITER.reset()
    return box


def _pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(buffer, "PNG")
    return buffer.getvalue()


def _token(link: str) -> str:
    assert link.startswith("https://portal.test/joining/"), link
    return link.rsplit("/", 1)[1]


GOOD = {
    "full_name": "Kavya Ramesh Menon",
    "date_of_birth": "1996-04-12",
    "gender": "Female",
    "marital_status": "Married",
    "spouse_name": "Arjun Menon",
    "father_name": "Ramesh Menon",
    "mother_name": "Lata Menon",
    "blood_group": "O+",
    "permanent_address": "12 Lake Road, Kadavanthra",
    "permanent_city": "Kochi",
    "permanent_state": "KL",
    "permanent_pincode": "682020",
    "phone": "+91 98470 12345",
    "email": "kavya.personal@gmail.com",
    "emergency_contact_name": "Arjun Menon",
    "emergency_contact_phone": "+91 98470 54321",
    "highest_education": "B.Tech",
    "specialization": "Computer Science",
    "total_experience": "4 years {company_name}",
    "previous_organisation": "Infopark Systems",
    "previous_designation": "Engineer",
    "previous_from": "2021-06-01",
    "previous_to": "2025-10-31",
    "reason_for_leaving": "Growth",
    "bank_name": "HDFC Bank",
    "account_holder_name": "Kavya R Menon",
    "account_number": "50100123456789",
    "ifsc": "hdfc0001234",
    "account_type": "Savings",
    "uan": "100123456789",
    "esi_number": "3112345678",
    "declaration": True,
}


async def _send(client, hr, email="kavya.personal@gmail.com", **extra):
    return await client.post(
        f"{API}/joining-forms",
        json={"candidate_email": email, "candidate_name": "Kavya", **extra},
        headers=bearer(hr),
    )


async def _submit(client, token, answers, files=()):
    return await client.post(
        f"{PUBLIC}/{token}",
        data={"answers": json.dumps(answers)},
        files=list(files) or None,
    )


async def test_the_standard_form_is_installed_once_and_hr_edits_it(client, session, tenant, outbox):
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Priya Hr")
    first = await client.get(f"{API}/joining-forms/templates", headers=bearer(hr))
    assert first.status_code == 200, first.text
    again = await client.get(f"{API}/joining-forms/templates", headers=bearer(hr))
    assert len(first.json()) == len(again.json()) == 1
    form = first.json()[0]
    assert form["is_default"] and form["name"] == "Employee joining form"
    keys = [f["key"] for f in form["fields"]]
    for key in (
        "full_name",
        "father_name",
        "permanent_pincode",
        "ifsc",
        "uan",
        "doc_pan",
        "declaration",
    ):
        assert key in keys, key
    gender = next(f for f in form["fields"] if f["key"] == "gender")
    assert gender["type"] == "choice" and gender["options"] == ["Male", "Female", "Other"]
    assert form["mapped_count"] > 30

    # Broken field lists are refused with the reason.
    base = {"name": "Short form", "fields": [], "is_default": False, "active": True}
    cases = [
        ([{"key": "a", "label": "A"}, {"key": "a", "label": "B"}], "share the key"),
        ([{"key": "x", "label": "X", "saves_to": "salary"}], "not a part of the record"),
        ([{"key": "c", "label": "C", "type": "choice", "options": ["Only"]}], "at least two"),
        (
            [
                {"key": "p1", "label": "P", "saves_to": "pan"},
                {"key": "p2", "label": "Q", "saves_to": "pan"},
            ],
            "Two fields fill",
        ),
        ([{"key": "Bad Key", "label": "B"}], "lower-case"),
    ]
    for fields, words in cases:
        r = await client.post(
            f"{API}/joining-forms/templates", json={**base, "fields": fields}, headers=bearer(hr)
        )
        assert r.status_code == 422 and words in r.text, (words, r.text)

    created = await client.post(
        f"{API}/joining-forms/templates",
        json={
            **base,
            "is_default": True,
            "fields": [
                {"key": "name", "label": "Full name", "saves_to": "full_name", "required": True},
                {"key": "pan_no", "label": "PAN", "saves_to": "pan", "type": "number"},
                {
                    "key": "tshirt",
                    "label": "T-shirt size",
                    "type": "choice",
                    "options": ["S", "M", "S"],
                },
            ],
        },
        headers=bearer(hr),
    )
    assert created.status_code == 201, created.text
    body = created.json()
    # A target fixes the type; repeated options collapse; the new default replaces the old.
    assert [f["type"] for f in body["fields"]] == ["text", "text", "choice"]
    assert body["fields"][2]["options"] == ["S", "M"]
    listed = (await client.get(f"{API}/joining-forms/templates", headers=bearer(hr))).json()
    assert [t["name"] for t in listed if t["is_default"]] == ["Short form"]

    targets = await client.get(f"{API}/joining-forms/targets", headers=bearer(hr))
    assert any(t["key"] == "bank.ifsc" for t in targets.json())

    employee = await make_person(session, tenant, role=UserRole.EMPLOYEE, name="Eve Employee")
    assert (
        await client.get(f"{API}/joining-forms/templates", headers=bearer(employee))
    ).status_code == 403


async def test_a_form_goes_out_comes_back_and_fills_the_joiner(
    client, session, tenant, other_tenant, outbox
):
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Priya Hr")
    sent = await _send(client, hr, cc_emails=["Payroll@Acme-Demo.com", "kavya.personal@gmail.com"],
                       candidate_code="cand-00042")  # fmt: skip
    assert sent.status_code == 201, sent.text
    body = sent.json()
    assert body["state"] == "sent" and body["emailed"] is True
    assert body["cc_emails"] == ["payroll@acme-demo.com"], "the joiner is not copied on their own"
    assert body["candidate_code"] == "CAND-00042"
    token = _token(body["link"])
    invite = outbox.sent[-1]
    assert invite.recipient_email == "kavya.personal@gmail.com"
    assert body["link"] in invite.html and "Fill in your joining form" in invite.html
    assert "you are joining" in invite.body

    # The same person twice, or someone already in the directory: refused.
    assert (await _send(client, hr)).status_code == 409
    existing = await make_person(session, tenant, role=UserRole.EMPLOYEE, name="Old Timer")
    old = await session.get(Employee, existing.employee_id)
    assert (await _send(client, hr, email=old.work_email)).status_code == 409

    # The link: the form, nothing filled in.
    page = await client.get(f"{PUBLIC}/{token}")
    assert page.status_code == 200, page.text
    shown = page.json()
    assert shown["state"] == "open" and shown["candidate_email"] == "kavya.personal@gmail.com"
    assert "answers" not in shown and shown["max_files_per_field"] == 5
    assert (await client.get(f"{PUBLIC}/not-a-token")).status_code == 410

    # Checked field by field, as the record checks them.
    bad = {
        **GOOD,
        "ifsc": "HDFC123",
        "permanent_pincode": "12345",
        "date_of_birth": (rules.india_today() + timedelta(days=3)).isoformat(),
        "gender": "Unknown",
        "declaration": False,
        "father_name": "",
        "previous_to": "2020-01-01",
    }
    refused = await _submit(client, token, bad)
    assert refused.status_code == 422, refused.text
    problems = refused.json()["detail"]["fields"]
    expected = ("ifsc", "permanent_pincode", "date_of_birth", "gender", "declaration")
    for key in (*expected, "father_name", "previous_to"):
        assert key in problems, key
    wrong_file = await _submit(
        client, token, GOOD, [("file:doc_pan", ("pan.txt", b"hello", "text/plain"))]
    )
    assert wrong_file.status_code == 422 and "doc_pan" in wrong_file.json()["detail"]["fields"]
    stray = await _submit(
        client, token, GOOD, [("file:full_name", ("x.pdf", _pdf(), "application/pdf"))]
    )
    assert stray.status_code == 422

    outbox.sent.clear()
    ok = await _submit(
        client,
        token,
        GOOD,
        [
            ("file:doc_pan", ("PAN card.pdf", _pdf(), "application/pdf")),
            ("file:doc_education", ("10th.png", _png(), "image/png")),
            ("file:doc_education", ("12th.pdf", _pdf(), "application/pdf")),
        ],
    )
    assert ok.status_code == 200, ok.text
    row = await session.scalar(
        select(JoiningFormRequest).where(JoiningFormRequest.id == body["id"])
    )
    await session.refresh(row)
    assert row.status == "submitted"
    raw = await session.scalar(
        text("SELECT answers FROM joining_form_requests WHERE id = :id"), {"id": row.id}
    )
    assert "50100123456789" not in raw, "answers are encrypted at rest"
    assert sorted(len(v) for v in row.files.values()) == [1, 2]

    # The people copied and the sender get the answers; the joiner's words stay words.
    to = sorted(m.recipient_email for m in outbox.sent)
    assert to == sorted(["payroll@acme-demo.com", hr.email.lower()])
    mail = outbox.sent[0]
    assert "Ramesh Menon" in mail.body and "Kerala" in mail.body and "50100123456789" in mail.body
    assert "4 years {company_name}" in mail.body
    assert "2 attached (10th.png, 12th.pdf)" in mail.body

    assert (await _submit(client, token, GOOD)).status_code == 409, "a form is sent back once"
    assert (await client.get(f"{PUBLIC}/{token}")).json()["state"] == "submitted"
    # Add employees asks only for the forms sent back, and gets this one.
    waiting = await client.get(f"{API}/joining-forms?state=submitted", headers=bearer(hr))
    assert waiting.status_code == 200, waiting.text
    assert [r["state"] for r in waiting.json()] == ["submitted"]

    # HR reads it (audited) and downloads a document.
    detail = await client.get(f"{API}/joining-forms/{row.id}", headers=bearer(hr))
    assert detail.status_code == 200, detail.text
    answers = {a["key"]: a for a in detail.json()["answers"]}
    assert answers["permanent_state"]["value"] == "Kerala"
    assert answers["date_of_birth"]["value"] == "12 Apr 1996"
    assert answers["ifsc"]["value"] == "HDFC0001234"
    assert [f["file_name"] for f in answers["doc_education"]["files"]] == ["10th.png", "12th.pdf"]
    reads = await session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.entity_id == row.id, AuditLog.action == AuditAction.SENSITIVE_READ
        )
    )
    assert reads == 1
    download = await client.get(f"{API}/joining-forms/{row.id}/files/doc_pan/0", headers=bearer(hr))
    assert download.status_code == 200 and download.content.startswith(b"%PDF")
    assert (
        await client.get(f"{API}/joining-forms/{row.id}/files/doc_pan/3", headers=bearer(hr))
    ).status_code == 404

    prefill = (await client.get(f"{API}/joining-forms/{row.id}/prefill", headers=bearer(hr))).json()
    assert (prefill["first_name"], prefill["last_name"]) == ("Kavya Ramesh", "Menon")
    assert prefill["gender"] == "female" and prefill["date_of_birth"] == "1996-04-12"
    assert prefill["personal_email"] == "kavya.personal@gmail.com"
    assert "Addresses" in prefill["copies"] and "Salary bank account" in prefill["copies"]
    assert prefill["documents"] == 3

    # Another workspace sees none of it.
    other_hr = await make_person(session, other_tenant, role=UserRole.ADMIN, name="Other Hr")
    assert (
        await client.get(f"{API}/joining-forms/{row.id}", headers=bearer(other_hr))
    ).status_code == 404
    assert (await client.get(f"{API}/joining-forms", headers=bearer(other_hr))).json() == []

    # Adding the joiner copies the answers, in one go.
    shift = Shift(
        tenant_id=tenant.id,
        code="ALT",
        name="General (2nd & 4th Sat off)",
        start_time=time(9, 30),
        end_time=time(18, 30),
        weekly_off_days=[7],
        alternate_off_weeks={"6": [2, 4]},
    )
    session.add(shift)
    await session.commit()
    joining = rules.india_today() + timedelta(days=10)
    employee_payload = {
        "employee_code": "NJ900",
        "first_name": prefill["first_name"],
        "last_name": prefill["last_name"],
        "work_email": "kavya.menon@acme-demo.com",
        "personal_email": prefill["personal_email"],
        "gender": prefill["gender"],
        "date_of_birth": prefill["date_of_birth"],
        "employment_type": "full_time",
        "date_of_joining": joining.isoformat(),
    }
    added = await client.post(
        f"{API}/joiners",
        json={
            "employee": employee_payload,
            "joining_request_id": str(row.id),
            "candidate_code": "CAND-00042",
            "shift_id": str(shift.id),
        },
        headers=bearer(hr),
    )
    assert added.status_code == 201, added.text
    result = added.json()
    assert result["shift_name"] == "General (2nd & 4th Sat off)"
    assert "Salary bank account" in result["copied_from_form"]
    assert "3 documents to their vault" in result["copied_from_form"]

    employee = await session.get(Employee, result["employee_id"])
    await session.refresh(employee)
    assert (employee.uan, employee.esi_number) == ("100123456789", "3112345678")
    profile = await session.scalar(
        select(EmployeeProfile).where(EmployeeProfile.employee_id == employee.id)
    )
    assert profile.personal["father_name"] == "Ramesh Menon"
    assert profile.personal["marital_status"] == "married"
    assert profile.addresses["permanent"]["state_code"] == "KL"
    assert profile.addresses["current"]["city"] == "Kochi"
    assert profile.emergency_contacts[0]["phone"] == "+91 98470 54321"
    assert profile.family_members[0]["relationship"] == "mother"
    assert profile.education[0]["specialisation"] == "Computer Science"
    assert profile.previous_employment[0]["employer"] == "Infopark Systems"
    assert profile.hiring_snapshot["anytimehire_candidate_id"] == "CAND-00042"
    assert profile.hiring_snapshot["joining_form"] == "Employee joining form"
    account = await session.scalar(
        select(EmployeeBankAccount).where(EmployeeBankAccount.employee_id == employee.id)
    )
    assert account.ifsc == "HDFC0001234" and account.account_holder_name == "Kavya R Menon"
    documents = (
        await session.scalars(
            select(EmployeeDocument).where(EmployeeDocument.employee_id == employee.id)
        )
    ).all()
    assert sorted(d.category for d in documents) == ["education", "education", "id_proof"]
    assert {d.verification_status for d in documents} == {"pending"}
    assignment = await session.scalar(
        select(ShiftAssignment).where(ShiftAssignment.employee_id == employee.id)
    )
    assert assignment.shift_id == shift.id and assignment.effective_from == joining

    await session.refresh(row)
    assert (row.status, row.employee_id, row.files) == ("added", employee.id, {})
    listed = (await client.get(f"{API}/joining-forms", headers=bearer(hr))).json()
    assert listed[0]["state"] == "added" and listed[0]["employee_code"] == "NJ900"
    # Added: no longer offered on Add employees.
    assert (
        await client.get(f"{API}/joining-forms?state=submitted", headers=bearer(hr))
    ).json() == []

    # The form cannot fill a second record; nothing of that attempt stays.
    twice = await client.post(
        f"{API}/joiners",
        json={
            "employee": {
                **employee_payload,
                "employee_code": "NJ901",
                "work_email": "k2@acme-demo.com",
            },
            "joining_request_id": str(row.id),
        },
        headers=bearer(hr),
    )
    assert twice.status_code == 409
    # What the request's session dependency does on an error.
    await session.rollback()
    assert (
        await session.scalar(
            select(func.count(Employee.id)).where(Employee.employee_code == "NJ901")
        )
        == 0
    )
    await session.refresh(row)
    assert row.status == "added" and str(row.employee_id) == result["employee_id"]


async def test_resend_expiry_withdrawal_and_delete(client, session, tenant, outbox):
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Priya Hr")
    sent = (await _send(client, hr, email="ravi@example.org")).json()
    first_token = _token(sent["link"])

    again = await client.post(f"{API}/joining-forms/{sent['id']}/resend", headers=bearer(hr))
    assert again.status_code == 200, again.text
    assert again.json()["send_count"] == 2
    second_token = _token(again.json()["link"])
    assert first_token != second_token
    assert (await client.get(f"{PUBLIC}/{first_token}")).status_code == 410, (
        "the older link is dead"
    )
    assert (await client.get(f"{PUBLIC}/{second_token}")).json()["state"] == "open"

    row = await session.get(JoiningFormRequest, sent["id"])
    row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()
    assert (await client.get(f"{PUBLIC}/{second_token}")).json()["state"] == "expired"
    assert (await _submit(client, second_token, GOOD)).status_code == 410
    listed = (await client.get(f"{API}/joining-forms", headers=bearer(hr))).json()
    assert listed[0]["state"] == "expired"
    assert (
        await client.get(f"{API}/joining-forms?state=submitted", headers=bearer(hr))
    ).json() == []
    assert (
        await client.get(f"{API}/joining-forms?state=bogus", headers=bearer(hr))
    ).status_code == 422

    third = _token(
        (await client.post(f"{API}/joining-forms/{sent['id']}/resend", headers=bearer(hr))).json()[
            "link"
        ]
    )
    cancelled = await client.post(f"{API}/joining-forms/{sent['id']}/cancel", headers=bearer(hr))
    assert cancelled.json()["state"] == "cancelled"
    assert (await client.get(f"{PUBLIC}/{third}")).json()["state"] == "cancelled"
    assert (await _submit(client, third, GOOD)).status_code == 410
    assert (
        await client.post(f"{API}/joining-forms/{sent['id']}/resend", headers=bearer(hr))
    ).status_code == 409

    deleted = await client.delete(f"{API}/joining-forms/{sent['id']}", headers=bearer(hr))
    assert deleted.status_code == 204
    assert (
        await session.scalar(
            select(func.count(JoiningFormRequest.id)).where(JoiningFormRequest.id == sent["id"])
        )
        == 0
    )
    assert (await client.get(f"{PUBLIC}/{third}")).status_code == 410

    employee = await make_person(session, tenant, role=UserRole.EMPLOYEE, name="Eve Employee")
    assert (await _send(client, employee, email="x@example.org")).status_code == 403


async def test_without_a_mail_relay_hr_gets_the_link_not_a_false_sent(
    client, session, tenant, outbox, monkeypatch
):
    hr = await make_person(session, tenant, role=UserRole.ADMIN, name="Priya Hr")

    async def console_only(_session, _tenant_id):
        return outbox, "console"

    monkeypatch.setattr(dispatch, "email_adapter_for", console_only)
    sent = await _send(client, hr, email="norelay@example.org")
    assert sent.status_code == 201, sent.text
    body = sent.json()
    assert body["emailed"] is False, "the development fallback only logs; nothing left the server"
    assert body["link"].startswith("https://portal.test/joining/")
    assert outbox.sent == []
    page = await client.get(f"{PUBLIC}/{_token(body['link'])}")
    assert page.json()["state"] == "open", "the link HR passes on works"
