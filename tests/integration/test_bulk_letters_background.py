"""Bulk letters are made in the background, and one failure does not sink the rest.

Each letter takes about a second (merge, PDF, storage). 200 appraisal letters
held HR's screen for minutes and a bigger batch outran the portal's 300 s
gateway, so HR read "timed out" while letters kept being made. The job now
answers at once and fills in as each letter lands.

Separately, a failed letter rolled the session back, which expired the HR
user, and every letter after it then failed on "greenlet_spawn has not been
called": one person without a salary sank the rest of the batch.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.documents import BulkLetterJob, IssuedLetter
from app.models.employee import Employee, EmploymentStatus
from app.models.tenant import Tenant
from app.models.user import User
from app.services.documents import service as letter_service
from tests.integration.conftest import requires_db
from tests.integration.test_letter_flow import _template

pytestmark = requires_db


async def _people(session: AsyncSession, tenant: Tenant, count: int) -> list[Employee]:
    people = [
        Employee(
            tenant_id=tenant.id,
            employee_code=f"BG{index:03d}",
            first_name=f"Person{index}",
            work_email=f"bg{index}@acme.test",
            status=EmploymentStatus.ACTIVE,
        )
        for index in range(count)
    ]
    session.add_all(people)
    await session.commit()
    return people


async def _letters_made(factory: async_sessionmaker[AsyncSession], tenant: Tenant) -> int:
    async with factory() as other:
        query = select(func.count()).select_from(IssuedLetter)
        return await other.scalar(query.where(IssuedLetter.tenant_id == tenant.id))


@pytest.fixture
def factory(engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)


@pytest.fixture
async def background(monkeypatch, factory):
    """The app's behaviour: answer with the job, make the letters afterwards."""
    monkeypatch.setattr(letter_service, "_make_letters_now_by_default", lambda: False)
    monkeypatch.setattr(letter_service, "_bulk_session_factory", lambda: factory)
    yield
    await letter_service.wait_for_bulk_letters()


async def test_a_failure_mid_batch_does_not_fail_every_letter_after_it(
    session: AsyncSession, tenant: Tenant, hr_user: User
) -> None:
    template = await _template(session, tenant, body="<p>Hi {{employee.first_name}}</p>")
    people = await _people(session, tenant, 4)
    ids = [people[0].id, people[1].id, uuid.uuid4(), people[2].id, people[3].id]

    job = await letter_service.issue_bulk(
        session, hr_user, template_id=template.id, employee_ids=ids, as_of=date(2026, 6, 1)
    )

    assert (job.succeeded, job.failed, job.status) == (4, 1, "completed")
    errors = [row["error"] for row in job.results if row["error"]]
    assert len(errors) == 1
    assert "not found" in errors[0].lower()
    assert [row["employee_id"] for row in job.results] == [str(i) for i in ids]


async def test_hr_is_answered_before_the_letters_are_made(
    session: AsyncSession, tenant: Tenant, hr_user: User, background, factory
) -> None:
    template = await _template(session, tenant, body="<p>Hi {{employee.first_name}}</p>")
    people = await _people(session, tenant, 6)

    job = await letter_service.issue_bulk(
        session,
        hr_user,
        template_id=template.id,
        employee_ids=[p.id for p in people],
        as_of=date(2026, 6, 1),
    )

    # Answered with the job alone: no letter is made yet.
    assert (job.status, job.total, job.succeeded, job.results) == ("running", 6, 0, [])
    assert await _letters_made(factory, tenant) == 0

    await letter_service.wait_for_bulk_letters()

    async with factory() as other:
        caller = await other.get(User, hr_user.id)
        done = await letter_service.get_bulk_job(other, caller, job.id)
        assert (done.status, done.succeeded, done.failed) == ("completed", 6, 0)
        references = {row["reference_number"] for row in done.results}
        assert len(references) == 6
    assert await _letters_made(factory, tenant) == 6


async def test_a_job_whose_server_stopped_reads_as_stopped(
    session: AsyncSession, tenant: Tenant, hr_user: User
) -> None:
    """A restart mid-batch leaves the job "running" for ever; HR is told it stopped."""
    template = await _template(session, tenant)
    job = BulkLetterJob(
        tenant_id=tenant.id,
        template_id=template.id,
        requested_by_user_id=hr_user.id,
        total=10,
        succeeded=3,
        status="running",
        results=[],
        started_at=datetime.now(UTC) - timedelta(minutes=20),
    )
    session.add(job)
    await session.commit()

    fresh = await letter_service.get_bulk_job(session, hr_user, job.id)
    assert fresh.status == "running"

    await session.execute(
        update(BulkLetterJob)
        .where(BulkLetterJob.id == job.id)
        .values(updated_at=datetime.now(UTC) - timedelta(minutes=6))
    )
    await session.commit()
    session.expunge_all()
    caller = await session.get(User, hr_user.id)
    stopped = await letter_service.get_bulk_job(session, caller, job.id)
    assert stopped.status == "stopped"

    # Only read that way: the row itself is not rewritten.
    stored = await session.scalar(select(BulkLetterJob.status).where(BulkLetterJob.id == job.id))
    assert stored == "running"


async def test_another_workspace_cannot_follow_the_job(
    session: AsyncSession, tenant: Tenant, hr_user: User, other_hr_user: User
) -> None:
    template = await _template(session, tenant)
    people = await _people(session, tenant, 1)
    job = await letter_service.issue_bulk(
        session,
        hr_user,
        template_id=template.id,
        employee_ids=[people[0].id],
        as_of=date(2026, 6, 1),
    )

    with pytest.raises(HTTPException) as caught:
        await letter_service.get_bulk_job(session, other_hr_user, job.id)
    assert caught.value.status_code == 404
