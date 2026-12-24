"""Joining announcement emails: strict workspace + legal-entity scoping."""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.employee import EmploymentStatus
from app.services.onboarding import announcements


def _emp(
    *,
    tenant_id: uuid.UUID,
    legal_entity_id: uuid.UUID | None,
    first_name: str,
    last_name: str = "",
    email: str | None = None,
    status: EmploymentStatus = EmploymentStatus.ACTIVE,
    manager_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        legal_entity_id=legal_entity_id,
        first_name=first_name,
        last_name=last_name,
        full_name=" ".join(p for p in (first_name, last_name) if p),
        employee_code=f"EMP-{first_name[:3].upper()}",
        work_email=email,
        status=status,
        manager_id=manager_id,
        designation="Engineer",
        date_of_joining=date(2026, 12, 24),
    )


def _scalar_result(value):
    return value


def _rows_result(rows):
    result = MagicMock()
    result.all.return_value = rows
    return result


@pytest.mark.asyncio
async def test_no_legal_entity_skips_company_wide_recipients():
    tenant_id = uuid.uuid4()
    joiner = _emp(
        tenant_id=tenant_id,
        legal_entity_id=None,
        first_name="Asha",
        email="asha@co.test",
    )
    session = AsyncMock()

    manager, team, manager_name = await announcements._collect_recipients(
        session,
        tenant_id,
        joiner,
        notify_manager=False,
        notify_active_employees=True,
    )

    assert manager is None
    assert team == []
    assert manager_name is None
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_collects_manager_and_deduplicates_legal_entity_employees():
    tenant_id = uuid.uuid4()
    entity_a = uuid.uuid4()
    manager = _emp(
        tenant_id=tenant_id,
        legal_entity_id=entity_a,
        first_name="Meera",
        last_name="Nair",
        email="meera@co.test",
    )
    joiner = _emp(
        tenant_id=tenant_id,
        legal_entity_id=entity_a,
        first_name="Asha",
        last_name="Rao",
        email="asha@co.test",
        manager_id=manager.id,
    )
    session = AsyncMock()
    session.scalar.return_value = manager
    session.execute.return_value = _rows_result(
        [
            ("Meera", "Nair", "MEERA@co.test"),  # already emailed as manager
            ("Asha", "Rao", "asha@co.test"),  # joiner herself
            ("Ravi", "Kumar", "ravi@co.test"),
            ("Ravi", "Dup", "  Ravi@co.test "),  # duplicate email
            ("Bad", "Email", "not-an-email"),  # invalid
        ]
    )

    got_manager, got_team, got_manager_name = await announcements._collect_recipients(
        session,
        tenant_id,
        joiner,
        notify_manager=True,
        notify_active_employees=True,
    )

    assert got_manager == ("Meera Nair", "meera@co.test")
    assert got_team == [("Ravi Kumar", "ravi@co.test")]
    assert got_manager_name == "Meera Nair"

    # Confirm the SQL query explicitly filters tenant_id, legal_entity_id, and ACTIVE.
    sql = str(session.execute.await_args.args[0])
    assert "employees.tenant_id" in sql
    assert "employees.legal_entity_id" in sql
    assert "employees.status" in sql
    assert "employees.id !=" in sql


@pytest.mark.asyncio
async def test_console_relay_returns_note_without_sending():
    tenant_id = uuid.uuid4()
    entity_a = uuid.uuid4()
    joiner = _emp(
        tenant_id=tenant_id,
        legal_entity_id=entity_a,
        first_name="Asha",
        email="asha@co.test",
    )
    user = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id)
    session = AsyncMock()
    session.scalar.side_effect = [joiner, SimpleNamespace(name="Entity A")]
    session.execute.return_value = _rows_result([("Ravi", "Kumar", "ravi@co.test")])
    fake_adapter = AsyncMock()

    with patch.object(
        announcements, "email_adapter_for", new=AsyncMock(return_value=(fake_adapter, "console"))
    ):
        sent, error = await announcements.send_joining_announcements(
            session,
            user,
            joiner.id,
            notify_manager=False,
            notify_active_employees=True,
        )

    assert sent == 0
    assert error == "No mail relay is set up for this workspace."
    fake_adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_sends_manager_and_team_emails_strictly_once_each():
    tenant_id = uuid.uuid4()
    entity_a = uuid.uuid4()
    manager = _emp(
        tenant_id=tenant_id,
        legal_entity_id=entity_a,
        first_name="Meera",
        last_name="Nair",
        email="meera@co.test",
    )
    joiner = _emp(
        tenant_id=tenant_id,
        legal_entity_id=entity_a,
        first_name="Asha",
        last_name="Rao",
        email="asha@co.test",
        manager_id=manager.id,
    )
    user = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id)
    session = AsyncMock()
    session.scalar.side_effect = [joiner, manager, SimpleNamespace(name="Entity A")]
    session.execute.return_value = _rows_result(
        [
            ("Meera", "Nair", "meera@co.test"),
            ("Ravi", "Kumar", "ravi@co.test"),
            ("Sana", "Patel", "sana@co.test"),
        ]
    )
    fake_adapter = AsyncMock()
    rendered = SimpleNamespace(text="hi", html="<p>hi</p>", images=())

    with (
        patch.object(
            announcements, "email_adapter_for", new=AsyncMock(return_value=(fake_adapter, "smtp"))
        ),
        patch.object(
            announcements,
            "email_wording",
            new=AsyncMock(return_value=("Sub {employee_name}", "Body")),
        ),
        patch.object(announcements.email_brand, "compose", new=AsyncMock(return_value=rendered)),
        patch.object(announcements.audit, "record", new=AsyncMock()) as audit_mock,
    ):
        sent, error = await announcements.send_joining_announcements(
            session,
            user,
            joiner.id,
            notify_manager=True,
            notify_active_employees=True,
        )

    assert sent == 3
    assert error is None
    addresses = [call.args[0].recipient_email for call in fake_adapter.send.await_args_list]
    assert addresses == ["meera@co.test", "ravi@co.test", "sana@co.test"]
    audit_mock.assert_awaited_once()
