"""Nobody waits on the mail relay.

On live each email took 3 to 8 s to send, and `notify` sent them while the
person who acted waited: publishing 58 payslips held HR's screen for 3.5
minutes, an announcement to 30 people for 7, and the browser said "timed out"
for things that had worked. Email, WhatsApp, push and chat are now queued in
the action's transaction and sent in the background once it commits.

The rest of the suite keeps the old in-line sending (so a test sees a message
at once); these tests switch it off and run the path the app runs.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.notifications import (
    Channel,
    Notification,
    NotificationPolicy,
    NotificationStatus,
)
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.services.notifications import dispatch
from app.services.notifications.adapters import ChannelAdapter, DeliveryResult
from app.services.payroll import run as run_service
from tests.integration.conftest import requires_db
from tests.integration.test_payroll_run_flow import (  # noqa: F401
    _approved_rules,
    _lock,
    _open_run,
    org,
)

pytestmark = requires_db

EVENT = "system.announcement"
PAYLOAD = {"title": "Office closed", "message": "The office is closed on Friday."}


class SlowRelay(ChannelAdapter):
    """A mail relay that takes its time, as Microsoft 365 and Gmail did on live."""

    name = "slow-relay"

    def __init__(self, seconds: float = 0.2) -> None:
        self.seconds = seconds
        self.sent: list[str] = []

    async def send(self, message):
        await asyncio.sleep(self.seconds)
        self.sent.append(message.recipient_email)
        return DeliveryResult(provider_message_id=f"slow-{len(self.sent)}")


class StuckRelay(ChannelAdapter):
    """Sends the first message, then hangs inside the second (a server stopping)."""

    name = "stuck-relay"

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.hung = asyncio.Event()

    async def send(self, message):
        self.sent.append(message.recipient_email)
        if len(self.sent) == 2:
            self.hung.set()
            await asyncio.Event().wait()
        return DeliveryResult(provider_message_id=f"stuck-{len(self.sent)}")


@pytest.fixture(autouse=True)
def restore_adapters():
    original = dict(dispatch._ADAPTERS)
    yield
    dispatch._ADAPTERS.clear()
    dispatch._ADAPTERS.update(original)


@pytest.fixture(autouse=True)
async def quiet_hours_off(session: AsyncSession, tenant: Tenant) -> None:
    """Quiet hours (21:00 to 08:00 IST) would hold the emails and tie the result to the clock."""
    session.add(NotificationPolicy(tenant_id=tenant.id, quiet_hours_enabled=False))
    await session.commit()


@pytest.fixture
def factory(engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)


@pytest.fixture
async def background(monkeypatch, factory):
    """The app's behaviour: queue in the action, send after its commit."""
    monkeypatch.setattr(dispatch, "_send_now_by_default", lambda: False)
    monkeypatch.setattr(dispatch, "_session_factory", lambda: factory)
    yield
    await dispatch.wait_for_background_delivery()


async def _people(session: AsyncSession, tenant: Tenant, count: int) -> list[User]:
    people = [
        User(
            tenant_id=tenant.id,
            email=f"person{index}@acme.test",
            password_hash="not-a-real-hash",
            full_name=f"Person {index}",
            role=UserRole.EMPLOYEE,
            is_active=True,
        )
        for index in range(count)
    ]
    session.add_all(people)
    await session.commit()
    return people


async def _rows(factory, event_key: str = EVENT) -> list[Notification]:
    async with factory() as fresh:
        return list(
            (
                await fresh.scalars(select(Notification).where(Notification.event_key == event_key))
            ).all()
        )


async def test_the_person_acting_never_waits_for_the_emails(
    session: AsyncSession, tenant: Tenant, background, factory
) -> None:
    people = await _people(session, tenant, 5)
    relay = SlowRelay(0.3)
    dispatch.register_adapter(Channel.EMAIL, relay)

    outcome = await dispatch.notify(
        session,
        tenant_id=tenant.id,
        event_key=EVENT,
        recipient_user_ids=[p.id for p in people],
        payload=PAYLOAD,
    )

    # Returned (and committed) without a single email: five at 0.3 s would be 1.5 s.
    assert relay.sent == []
    assert outcome.sent == 5, "the five in-app notices, written with the action"
    rows = await _rows(factory)
    assert Counter(r.channel for r in rows) == {Channel.EMAIL: 5, Channel.IN_APP: 5}
    assert {r.status for r in rows if r.channel is Channel.IN_APP} == {NotificationStatus.DELIVERED}

    await dispatch.wait_for_background_delivery()
    assert sorted(relay.sent) == sorted(p.email for p in people), "each person once"
    emails = [r for r in await _rows(factory) if r.channel is Channel.EMAIL]
    assert {r.status for r in emails} == {NotificationStatus.SENT}
    assert all(r.next_attempt_at is None and r.attempt_count == 1 for r in emails)


async def test_an_action_that_rolls_back_tells_nobody(
    session: AsyncSession, tenant: Tenant, background, factory
) -> None:
    people = await _people(session, tenant, 3)
    relay = SlowRelay(0.01)
    dispatch.register_adapter(Channel.EMAIL, relay)

    await dispatch.notify(
        session,
        tenant_id=tenant.id,
        event_key=EVENT,
        recipient_user_ids=[p.id for p in people],
        payload=PAYLOAD,
        commit=False,
    )
    await session.rollback()
    await dispatch.wait_for_background_delivery()

    assert relay.sent == []
    assert await _rows(factory) == []
    # Nothing left armed for the session's next, unrelated commit.
    assert dispatch._AFTER_COMMIT_KEY not in session.sync_session.info


async def test_two_delivery_passes_at_once_send_each_message_once(
    session: AsyncSession, tenant: Tenant, factory
) -> None:
    """A background pass and the scheduler's job (or two API workers) overlap."""
    people = await _people(session, tenant, 6)
    relay = SlowRelay(0.05)
    dispatch.register_adapter(Channel.EMAIL, relay)
    await dispatch.notify(
        session,
        tenant_id=tenant.id,
        event_key=EVENT,
        recipient_user_ids=[p.id for p in people],
        payload=PAYLOAD,
        deliver=False,
    )
    assert relay.sent == []

    async def one_pass() -> int:
        async with factory() as own:
            return await dispatch.process_due_notifications(own, tenant.id)

    results = await asyncio.gather(one_pass(), one_pass(), one_pass())

    assert sum(results) == 6
    assert Counter(relay.sent) == Counter(p.email for p in people), "nobody twice"


async def test_a_pass_cut_off_mid_way_resends_at_most_the_one_in_flight(
    session: AsyncSession, tenant: Tenant, factory
) -> None:
    people = await _people(session, tenant, 4)
    stuck = StuckRelay()
    dispatch.register_adapter(Channel.EMAIL, stuck)
    await dispatch.notify(
        session,
        tenant_id=tenant.id,
        event_key=EVENT,
        recipient_user_ids=[p.id for p in people],
        payload=PAYLOAD,
        deliver=False,
    )

    async def one_pass() -> int:
        async with factory() as own:
            return await dispatch.process_due_notifications(own, tenant.id)

    cut_off = asyncio.create_task(one_pass())
    await asyncio.wait_for(stuck.hung.wait(), timeout=10)
    cut_off.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await cut_off

    # The first went and is recorded as sent; the rest are still held by the
    # dead pass's lease, so a pass now does not touch them.
    emails = [r for r in await _rows(factory) if r.channel is Channel.EMAIL]
    assert sum(r.status is NotificationStatus.SENT for r in emails) == 1
    assert await one_pass() == 0

    # The lease runs out: the rest go, the one that was in flight among them.
    async with factory() as own:
        await own.execute(
            update(Notification)
            .where(Notification.status == NotificationStatus.QUEUED)
            .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await own.commit()
    relay = SlowRelay(0.01)
    dispatch.register_adapter(Channel.EMAIL, relay)
    assert await one_pass() == 3

    everyone = Counter(stuck.sent) + Counter(relay.sent)
    assert set(everyone) == {p.email for p in people}
    assert sum(everyone.values()) <= len(people) + 1, "at most the one in flight twice"


async def _approved_run(session: AsyncSession, org):  # noqa: F811
    await _approved_rules(session, org)
    run = await _open_run(session, org, 4)
    session.add(_lock(org["tenant"], org["maker"], 2026, 4))
    await session.commit()
    await run_service.compute_run(session, org["maker"], run.id)
    await run_service.approve_run(session, org["checker"], run.id)
    # Whatever those steps told people has gone before the test counts emails.
    await dispatch.wait_for_background_delivery()
    return run


async def test_publishing_payslips_returns_before_any_email_goes(
    session: AsyncSession,
    org,  # noqa: F811
    background,
    factory,
) -> None:
    run = await _approved_run(session, org)
    relay = SlowRelay(0.3)
    dispatch.register_adapter(Channel.EMAIL, relay)

    published = await run_service.publish_run(session, org["checker"], run.id)

    assert published.published_at is not None
    assert relay.sent == [], "HR is not kept waiting while the payslip emails go"
    await dispatch.wait_for_background_delivery()
    people = [org[key] for key in ("maker", "checker", "meera", "ravi")]
    assert Counter(relay.sent) == Counter(p.email for p in people)


async def test_two_publish_clicks_at_once_publish_and_notify_once(
    session: AsyncSession,
    org,  # noqa: F811
    factory,
) -> None:
    """The browser said "timed out" while the first was still running; HR clicked again."""
    run = await _approved_run(session, org)

    async def click() -> str:
        async with factory() as own:
            checker = await own.get(User, org["checker"].id)
            try:
                await run_service.publish_run(own, checker, run.id)
            except HTTPException as exc:
                return str(exc.status_code)
            return "published"

    results = await asyncio.gather(click(), click())

    assert sorted(results) == ["409", "published"]
    in_app = [
        r for r in await _rows(factory, "payroll.payslip.published") if r.channel is Channel.IN_APP
    ]
    assert len(in_app) == 4, "each of the four told once, not twice"
