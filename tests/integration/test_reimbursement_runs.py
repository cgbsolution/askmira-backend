"""Reimbursement runs: claims paid back apart from salary, against a real database.

What HR does on the payroll page, through the API:

* Opens a run for a company and month (not a future month, not a second open
  one), collects every approved claim not yet paid, and has somebody else
  approve and lock it, after fresh proof of identity.
* Locking marks each claim paid by the run: no later run, no other open run
  and no full and final settlement pays it again.
* A locked run is not collected again or deleted; it is marked paid on a real
  date, not one in the future or before its month.
* An open run can be deleted, and nothing on it was paid.
* The sheet comes out as an audited Excel download.
* Another workspace sees none of it.
* Two clicks at once (Approve twice, Collect while somebody approves) run one
  after the other: the run is locked once, with one audit row.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import uuid
from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException
from openpyxl import load_workbook
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.security import hash_password
from app.models.audit import AuditLog
from app.models.expenses import ExpenseClaim, ExpenseClaimStatusEnum
from app.models.loans import ClaimStatus, ReimbursementClaim, ReimbursementComponent
from app.models.reimbursement_run import ReimbursementRun, ReimbursementRunLine
from app.models.user import User
from app.services.attendance.service import local_today
from app.services.exit_workflow import operations
from app.services.payroll import reimbursement_run as reimbursement_service
from tests.integration import platform_support
from tests.integration.conftest import requires_db
from tests.integration.platform_support import bearer
from tests.integration.test_payroll_money_flow import (
    _claim,
    _org,
    _reimburse,
    _through_both_stages,
)

pytestmark = requires_db

client = platform_support.client

PASSWORD = "Correct-Horse-42"
BASE = "/api/v1/payroll/reimbursement-runs"
APPROVE = "reimbursement.run_approve"


async def _approved_claim(session, org, amount: str, day: int) -> uuid.UUID:
    claim_id = await _claim(session, org, "staff", amount, day)
    await _through_both_stages(session, org, claim_id)
    return claim_id


async def _with_passwords(session, org) -> None:
    for who in ("maker", "checker"):
        org[who].password_hash = hash_password(PASSWORD)
    await session.commit()


async def _step_up(client, user) -> None:
    challenge = (
        await client.post(
            "/api/v1/opsec/step-up", json={"action_key": APPROVE}, headers=bearer(user)
        )
    ).json()
    if challenge.get("satisfied"):
        return
    proved = await client.post(
        f"/api/v1/opsec/step-up/{challenge['challenge_id']}",
        json={"password": PASSWORD},
        headers=bearer(user),
    )
    assert proved.json()["satisfied"] is True, proved.text


async def _claim_row(session, claim_id) -> ExpenseClaim:
    claim = await session.scalar(select(ExpenseClaim).where(ExpenseClaim.id == claim_id))
    await session.refresh(claim)
    return claim


async def test_hr_opens_collects_approves_and_pays_a_run_through_the_api(
    client, session, tenant, legal_entity, location
) -> None:
    org = await _org(session, tenant, legal_entity, location)
    await _with_passwords(session, org)
    maker, checker, staff = org["maker"], org["checker"], org["staff"]
    claim_id = await _approved_claim(session, org, "1250.50", 12)
    september = {"legal_entity_id": str(legal_entity.id), "period_year": 2026, "period_month": 9}

    # Only HR opens one; not for a month still to come, nor for a company it doesn't have.
    assert (await client.post(BASE, json=september, headers=bearer(staff))).status_code == 403
    assert (await client.get(BASE, headers=bearer(staff))).status_code == 403
    today = await local_today(session, maker)
    ahead = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    future = {**september, "period_year": ahead[0], "period_month": ahead[1]}
    assert (await client.post(BASE, json=future, headers=bearer(maker))).status_code == 422
    stranger = {**september, "legal_entity_id": str(uuid.uuid4())}
    assert (await client.post(BASE, json=stranger, headers=bearer(maker))).status_code == 404
    bad_month = {**september, "period_month": 13}
    assert (await client.post(BASE, json=bad_month, headers=bearer(maker))).status_code == 422

    created = await client.post(BASE, json=september, headers=bearer(maker))
    assert created.status_code == 201, created.text
    run = created.json()
    assert (run["status"], run["item_count"], Decimal(run["total_amount"])) == (
        "draft",
        0,
        Decimal("0"),
    )
    url = f"{BASE}/{run['id']}"
    # One open run per company and month.
    again = await client.post(BASE, json=september, headers=bearer(maker))
    assert again.status_code == 409, again.text

    # Nothing to approve before it is collected.
    assert (await client.post(f"{url}/approve", headers=bearer(checker))).status_code == 409

    collected = await client.post(f"{url}/collect", headers=bearer(maker))
    assert collected.status_code == 200, collected.text
    run = collected.json()
    assert run["status"] == "pending_review"
    assert (run["employee_count"], run["item_count"]) == (1, 1)
    assert Decimal(run["total_amount"]) == Decimal("1250.50")
    assert {s["key"]: s["status"] for s in run["sources"]}["expense_claims"] == "included"
    assert run["collected_by_user_id"] == str(maker.id)
    assert (await _claim_row(session, claim_id)).status is ExpenseClaimStatusEnum.APPROVED

    listed = (await client.get(BASE, headers=bearer(checker))).json()
    assert [(r["id"], r["legal_entity_name"]) for r in listed["items"]] == [
        (run["id"], legal_entity.name)
    ]
    detail = (await client.get(url, headers=bearer(checker))).json()
    assert [e["employee_code"] for e in detail["employees"]] == ["STAFF"]
    [line] = detail["lines"]
    assert (line["source_type"], line["source_id"], Decimal(line["amount"])) == (
        "expense_claim",
        str(claim_id),
        Decimal("1250.50"),
    )

    # Maker-checker: whoever collected it is refused before any password is asked.
    own = await client.post(f"{url}/approve", headers=bearer(maker))
    assert own.status_code == 403, own.text
    asked = await client.post(f"{url}/approve", headers=bearer(checker))
    assert asked.status_code == 428
    assert asked.headers["X-Step-Up-Action"] == APPROVE
    assert (await _claim_row(session, claim_id)).status is ExpenseClaimStatusEnum.APPROVED

    await _step_up(client, checker)
    approved = await client.post(f"{url}/approve", headers=bearer(checker))
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["approved_by_name"] == checker.full_name
    claim = await _claim_row(session, claim_id)
    assert claim.status is ExpenseClaimStatusEnum.REIMBURSED
    assert claim.reimbursed_in_reimbursement_run_id == uuid.UUID(run["id"])
    assert claim.reimbursed_in_run_id is None

    # Locked: not collected again, not deleted, not approved twice.
    for method, path in (("post", "/collect"), ("delete", ""), ("post", "/approve")):
        refused = await getattr(client, method)(f"{url}{path}", headers=bearer(checker))
        assert refused.status_code == 409, (path, refused.text)

    # Paid on a real date only.
    for wrong in (date(2026, 8, 31), date(today.year + 1, 1, 1)):
        refused = await client.post(
            f"{url}/mark-paid", json={"payment_date": str(wrong)}, headers=bearer(checker)
        )
        assert refused.status_code == 422, refused.text
    paid = await client.post(
        f"{url}/mark-paid", json={"payment_date": "2026-10-05"}, headers=bearer(checker)
    )
    assert paid.status_code == 200, paid.text
    assert (paid.json()["status"], paid.json()["payment_date"]) == ("paid", "2026-10-05")
    twice = await client.post(f"{url}/mark-paid", json={}, headers=bearer(checker))
    assert twice.status_code == 409

    # The sheet: one row per person with their total, and the claims behind it.
    sheet = await client.get(f"{url}/sheet.xlsx", headers=bearer(checker))
    assert sheet.status_code == 200, sheet.text
    assert "reimbursements-2026-09.xlsx" in sheet.headers["content-disposition"]
    book = load_workbook(io.BytesIO(sheet.content), data_only=True)
    assert book.sheetnames == ["Reimbursements", "Claims"]
    rows = list(book["Reimbursements"].iter_rows(values_only=True))
    staff_row = next(row for row in rows if row[1] == "STAFF")
    assert (staff_row[3], Decimal(str(staff_row[4]))) == (1, Decimal("1250.50"))
    total_row = next(row for row in rows if row[2] == "Total")
    assert Decimal(str(total_row[4])) == Decimal("1250.50")
    assert any("not in the September 2026 payroll run" in str(row[0]) for row in rows[:4])
    claim_rows = list(book["Claims"].iter_rows(values_only=True))
    assert any(
        row[0] == "STAFF" and Decimal(str(row[4])) == Decimal("1250.50")
        for row in claim_rows
        if isinstance(row[4], int | float)
    )

    actions = [
        (a.action.value, (a.changes or {}).get("step"))
        for a in (
            await session.scalars(
                select(AuditLog)
                .where(AuditLog.entity_type == "reimbursement_run")
                .order_by(AuditLog.created_at)
            )
        ).all()
    ]
    assert [a for a, _ in actions] == ["create", "update", "approve", "update", "export"]
    assert actions[1][1] == "collect" and actions[3][1] == "paid"

    # Next month there is nothing left to pay.
    october = await client.post(BASE, json={**september, "period_month": 10}, headers=bearer(maker))
    collected = await client.post(f"{BASE}/{october.json()['id']}/collect", headers=bearer(maker))
    assert (collected.json()["status"], collected.json()["item_count"]) == ("draft", 0)
    empty_sheet = await client.get(
        f"{BASE}/{october.json()['id']}/sheet.xlsx", headers=bearer(maker)
    )
    assert empty_sheet.status_code == 409


async def test_a_claim_on_two_open_runs_is_paid_by_whichever_is_locked_first(
    session, tenant, legal_entity, location
) -> None:
    org = await _org(session, tenant, legal_entity, location)
    claim_id = await _approved_claim(session, org, "800", 8)
    september = await _reimburse(session, org, 2026, 9)
    october = await _reimburse(session, org, 2026, 10)
    assert september.item_count == october.item_count == 1
    # A refused approval rolls the session back, which expires loaded rows.
    september_id, october_id = september.id, october.id

    await reimbursement_service.approve_run(session, org["checker"], september_id)
    with pytest.raises(HTTPException) as exc:
        await reimbursement_service.approve_run(session, org["checker"], october_id)
    assert exc.value.status_code == 409
    assert "paid" in exc.value.detail
    for who in ("maker", "checker"):
        await session.refresh(org[who])
    october = await reimbursement_service.get_run(session, org["maker"], october_id)
    assert october.status == "pending_review", "nothing of a refused approval is kept"
    claim = await _claim_row(session, claim_id)
    assert claim.reimbursed_in_reimbursement_run_id == september_id

    # Collected again, the October run no longer holds it.
    october = await reimbursement_service.collect_run(session, org["maker"], october_id)
    assert (october.status, october.item_count) == ("draft", 0)


async def test_a_claim_is_settled_in_full_and_final_only_until_a_run_pays_it(
    session, tenant, legal_entity, location
) -> None:
    org = await _org(session, tenant, legal_entity, location)
    claim_id = await _approved_claim(session, org, "450", 4)
    _, owed = await operations.open_claims(session, org["maker"], org["staff_emp"].id)
    assert [c.id for c in owed] == [claim_id]

    run = await _reimburse(session, org, 2026, 9)
    await reimbursement_service.approve_run(session, org["checker"], run.id)
    _, owed = await operations.open_claims(session, org["maker"], org["staff_emp"].id)
    assert owed == []


async def test_an_open_run_is_deleted_with_its_lines_and_the_month_reopens(
    client, session, tenant, legal_entity, location
) -> None:
    org = await _org(session, tenant, legal_entity, location)
    claim_id = await _approved_claim(session, org, "999.99", 9)
    run = await _reimburse(session, org, 2026, 9)
    assert run.item_count == 1

    assert (
        await client.delete(f"{BASE}/{run.id}", headers=bearer(org["staff"]))
    ).status_code == 403
    deleted = await client.delete(f"{BASE}/{run.id}", headers=bearer(org["checker"]))
    assert deleted.status_code == 204, deleted.text
    assert (await client.get(f"{BASE}/{run.id}", headers=bearer(org["checker"]))).status_code == 404
    assert await session.scalar(select(func.count()).select_from(ReimbursementRunLine)) == 0
    assert await session.scalar(select(func.count()).select_from(ReimbursementRun)) == 0
    assert (await _claim_row(session, claim_id)).status is ExpenseClaimStatusEnum.APPROVED
    audit = await session.scalar(
        select(AuditLog).where(
            AuditLog.entity_type == "reimbursement_run", AuditLog.action == "delete"
        )
    )
    assert audit is not None and audit.entity_id == run.id

    # The month is free for a new run, which pays the claim.
    again = await _reimburse(session, org, 2026, 9)
    assert again.item_count == 1


async def test_another_workspace_cannot_see_or_touch_a_run(
    client, session, tenant, other_tenant, legal_entity, location, other_hr_user
) -> None:
    org = await _org(session, tenant, legal_entity, location)
    await _approved_claim(session, org, "500", 5)
    run = await _reimburse(session, org, 2026, 9)
    url = f"{BASE}/{run.id}"
    theirs = bearer(other_hr_user)

    assert (await client.get(BASE, headers=theirs)).json()["items"] == []
    for method, path in (
        ("get", ""),
        ("post", "/collect"),
        ("post", "/approve"),
        ("delete", ""),
        ("get", "/sheet.xlsx"),
    ):
        refused = await getattr(client, method)(f"{url}{path}", headers=theirs)
        assert refused.status_code == 404, (path, refused.text)
    into_ours = await client.post(
        BASE,
        json={"legal_entity_id": str(legal_entity.id), "period_year": 2026, "period_month": 8},
        headers=theirs,
    )
    assert into_ours.status_code == 404
    run = await reimbursement_service.get_run(session, org["maker"], run.id)
    assert (run.status, run.item_count) == ("pending_review", 1)


async def _in_own_session(engine, user_id, step):
    """One request: its own session, as the person who made it."""
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as own:
        who = await own.get(User, user_id)
        try:
            await step(own, who)
            return 200
        except HTTPException as exc:
            return exc.status_code


async def test_approve_clicked_twice_at_once_locks_the_run_once(
    engine, session, tenant, legal_entity, location
) -> None:
    org = await _org(session, tenant, legal_entity, location)
    # A salary reimbursement claim (fuel): approving the same run twice would
    # pass its "paid elsewhere" check, so only the run's lock stops a double.
    session.add(
        ReimbursementComponent(
            tenant_id=tenant.id, code="FUEL", name="Fuel", annual_entitlement=Decimal("24000")
        )
    )
    claim = ReimbursementClaim(
        tenant_id=tenant.id,
        employee_id=org["staff_emp"].id,
        component_code="FUEL",
        financial_year="2026-27",
        amount=Decimal("3000"),
        accepted_amount=Decimal("2500"),
        status=ClaimStatus.PARTIAL,
    )
    session.add(claim)
    await session.commit()
    claim_id = claim.id
    run = await _reimburse(session, org, 2026, 9)
    assert run.item_count == 1
    run_id = run.id

    # Both requests meet just before the lock (at the step-up check), so
    # neither can finish before the other has read the run. With the run's row
    # locked the second cannot get there until the first is done, so the first
    # waits a moment for it and goes on alone.
    arrived: list[int] = []
    both_here = asyncio.Event()

    async def meet() -> None:
        arrived.append(1)
        if len(arrived) == 2:
            both_here.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(both_here.wait(), timeout=3)

    async def approve(own, who):
        await reimbursement_service.approve_run(own, who, run_id, confirm=meet)

    outcomes = await asyncio.gather(
        _in_own_session(engine, org["checker"].id, approve),
        _in_own_session(engine, org["checker"].id, approve),
    )
    assert sorted(outcomes) == [200, 409]
    approvals = await session.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.entity_type == "reimbursement_run",
            AuditLog.entity_id == run_id,
            AuditLog.action == "approve",
        )
    )
    assert approvals == 1
    paid = await session.scalar(select(ReimbursementClaim).where(ReimbursementClaim.id == claim_id))
    await session.refresh(paid)
    assert paid.paid_in_reimbursement_run_id == run_id


async def test_collect_while_somebody_approves_never_reopens_a_locked_run(
    engine, session, tenant, legal_entity, location
) -> None:
    org = await _org(session, tenant, legal_entity, location)
    claim_id = await _approved_claim(session, org, "650", 6)
    run = await _reimburse(session, org, 2026, 9)
    run_id = run.id

    async def approve(own, who):
        await reimbursement_service.approve_run(own, who, run_id)

    async def collect(own, who):
        await reimbursement_service.collect_run(own, who, run_id)

    approved, _collected = await asyncio.gather(
        _in_own_session(engine, org["checker"].id, approve),
        _in_own_session(engine, org["maker"].id, collect),
    )
    # Whichever went first, the run ends locked with the claim on it, paid once.
    assert approved == 200
    run = await reimbursement_service.get_run(session, org["maker"], run_id, for_update=True)
    await session.commit()
    assert (run.status, run.item_count) == ("approved", 1)
    lines = await session.scalar(
        select(func.count())
        .select_from(ReimbursementRunLine)
        .where(ReimbursementRunLine.run_id == run_id)
    )
    assert lines == 1
    assert (await _claim_row(session, claim_id)).reimbursed_in_reimbursement_run_id == run_id


async def test_open_run_clicked_twice_at_once_answers_409_not_500(
    engine, session, tenant, legal_entity, location
) -> None:
    """The second request misses the first's run (not committed yet) and meets
    the unique index instead: it must still be told, not crash."""
    org = await _org(session, tenant, legal_entity, location)
    maker_id = org["maker"].id
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def second_click():
        async with factory() as own:
            who = await own.get(User, maker_id)
            try:
                await reimbursement_service.create_run(
                    own, who, legal_entity_id=legal_entity.id, period_year=2026, period_month=9
                )
                return 201, ""
            except HTTPException as exc:
                return exc.status_code, exc.detail

    async with factory() as first:
        first.add(
            ReimbursementRun(
                tenant_id=tenant.id,
                legal_entity_id=legal_entity.id,
                period_year=2026,
                period_month=9,
                status="draft",
                created_by_user_id=maker_id,
            )
        )
        await first.flush()  # holds September open, not committed yet
        waiting = asyncio.create_task(second_click())
        await asyncio.sleep(1.5)  # the second is now waiting on the index
        await first.commit()
        code, detail = await waiting

    assert code == 409, detail
    assert "was opened just now" in detail and legal_entity.name in detail
    assert await session.scalar(select(func.count()).select_from(ReimbursementRun)) == 1
