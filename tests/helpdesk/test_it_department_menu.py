"""The IT department is offered the tickets assigned to them, whoever the helpdesk's sync names."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.services.products import service


class _Session:
    def __init__(self, links: list, department: str | None) -> None:
        self.links, self.department = links, department

    async def scalars(self, _: object) -> SimpleNamespace:
        return SimpleNamespace(all=lambda: self.links)

    async def scalar(self, _: object) -> str | None:
        return self.department


async def roles(department: str | None, *, members=None, product="helpdesk", employee=True):
    user = SimpleNamespace(
        tenant_id=uuid.uuid4(),
        email="IT@a.in",
        employee_id=uuid.uuid4() if employee else None,
    )
    link = SimpleNamespace(product=product, member_roles=members)
    return await service.my_roles(_Session([link], department), user)


@pytest.mark.parametrize("name", ["Information Technology", " it "])
async def test_the_it_department_is_named_when_the_sync_left_them_out(name: str) -> None:
    assert await roles(name) == {"helpdesk": service.IT_DEPARTMENT}


async def test_the_helpdesks_own_word_comes_first() -> None:
    members = {"it@a.in": "engineer"}
    assert await roles("Information Technology", members=members) == {"helpdesk": "engineer"}


async def test_nobody_else_gains_anything() -> None:
    assert await roles("Finance") == {}
    assert await roles("IT Sales") == {}
    assert await roles(None) == {}
    assert await roles("Information Technology", employee=False) == {}
    assert await roles("Information Technology", product="expense") == {}
