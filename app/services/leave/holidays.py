"""Which holidays apply to whom.

One resolver for every module that needs "is this date a holiday for this
person": attendance marks the day HOLIDAY, leave skips it when counting days,
the calendars show it. Before this existed attendance applied every holiday in
the tenant to everyone — a Karnataka-only holiday became a paid day off in
Maharashtra, and an optional holiday became a holiday for all.

A holiday applies to an employee when it is mandatory and either national
(no state, no location), for the state of their work location, or for their
work location itself — and, when it names a legal entity, only to that
company's people. An optional (restricted) holiday applies only to the people
who opted in to it (`OptionalHolidaySelection`), and only where it would
otherwise apply to them.

Projects have calendars too. A holiday that names a project applies only to
the people on it. Each project can also switch off, from a date, the national
holidays, the state ones (a state's or an office's) or its own
(`ProjectHolidayRule`): state and project together decide what its people get.
Holidays before that date are untouched, so a month already worked out is
unchanged.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import tenant_scoped
from app.models.employee import Employee
from app.models.leave import Holiday, OptionalHolidaySelection, ProjectHolidayRule
from app.models.org import Location
from app.models.user import User

__all__ = [
    "Layer",
    "holiday_applies",
    "holiday_layer",
    "holiday_records_for_employees",
    "holidays_for_employees",
    "in_project_calendar",
    "layer_on",
    "project_rules",
    "rule_on",
]

#: The three kinds of holiday a project switches on and off.
Layer = Literal["national", "state", "own"]


def holiday_layer(holiday: Holiday) -> Layer:
    """Which of a project's switches a holiday answers to. An office's holiday
    goes with the state ones: both follow where the person works."""
    if holiday.project_id is not None:
        return "own"
    if holiday.state_code is not None or holiday.location_id is not None:
        return "state"
    return "national"


def rule_on(rules: Sequence[ProjectHolidayRule], day: date) -> ProjectHolidayRule | None:
    """The rule in force on a day; `rules` come latest start first."""
    return next((rule for rule in rules if rule.effective_from <= day), None)


def layer_on(rule: ProjectHolidayRule | None, layer: Layer) -> bool:
    """Whether a layer is on; a project with no rule has all three."""
    if rule is None:
        return True
    return {"national": rule.national_on, "state": rule.state_on, "own": rule.own_on}[layer]


async def project_rules(
    session: AsyncSession, user: User
) -> dict[uuid.UUID, list[ProjectHolidayRule]]:
    """Every project's holiday switches over time, the latest start first."""
    rules: dict[uuid.UUID, list[ProjectHolidayRule]] = {}
    for rule in (
        await session.scalars(
            tenant_scoped(
                select(ProjectHolidayRule).order_by(ProjectHolidayRule.effective_from.desc()),
                ProjectHolidayRule,
                user,
            )
        )
    ).all():
        rules.setdefault(rule.project_id, []).append(rule)
    return rules


def in_project_calendar(
    holiday: Holiday,
    *,
    project_id: uuid.UUID | None,
    rules: Sequence[ProjectHolidayRule] = (),
) -> bool:
    """Whether a holiday is on the calendar of the people of this project (or of
    nobody's project, with `project_id` None).

    Another project's holidays never are. The rest are, unless the project had
    switched their layer off by that day.
    """
    if holiday.project_id is not None and holiday.project_id != project_id:
        return False
    return layer_on(rule_on(rules, holiday.holiday_date), holiday_layer(holiday))


def holiday_applies(
    holiday: Holiday,
    *,
    state_code: str | None,
    location_id: uuid.UUID | None,
    legal_entity_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    rules: Sequence[ProjectHolidayRule] = (),
    include_optional: bool = False,
) -> bool:
    """Whether a holiday covers someone at this state and location, on this project.

    Optional holidays never apply by place alone; pass `include_optional` to
    ask only "is this person's place in its scope" (to offer it, or to honour
    an opt-in).
    """
    if holiday.is_optional and not include_optional:
        return False
    if not in_project_calendar(holiday, project_id=project_id, rules=rules):
        return False
    if holiday.legal_entity_id is not None and holiday.legal_entity_id != legal_entity_id:
        return False
    if holiday.location_id is not None:
        return holiday.location_id == location_id
    if holiday.state_code is not None:
        return state_code is not None and holiday.state_code == state_code
    return True


async def holidays_for_employees(
    session: AsyncSession,
    user: User,
    employee_ids: list[uuid.UUID],
    start: date,
    end: date,
) -> dict[uuid.UUID, dict[date, str]]:
    """Holidays per employee over a date range, as `{id: {date: name}}`."""
    records = await holiday_records_for_employees(session, user, employee_ids, start, end)
    return {
        employee_id: {day: holiday.name for day, holiday in days.items()}
        for employee_id, days in records.items()
    }


async def holiday_records_for_employees(
    session: AsyncSession,
    user: User,
    employee_ids: list[uuid.UUID],
    start: date,
    end: date,
) -> dict[uuid.UUID, dict[date, Holiday]]:
    """Holidays per employee over a date range, as `{id: {date: Holiday}}`.

    Mandatory holidays for their place and company, plus the optional ones
    they opted in to. Four queries regardless of headcount: the employees'
    places, the projects' rules, the tenant's holidays in the range, and the
    opt-ins in the range.
    Where two holidays fall on one date for someone, a paid one wins: the day
    is never less paid because a second calendar also lists it.
    """
    if not employee_ids:
        return {}

    places = (
        await session.execute(
            tenant_scoped(
                select(
                    Employee.id,
                    Employee.location_id,
                    Location.state_code,
                    Employee.legal_entity_id,
                    Employee.project_id,
                )
                .outerjoin(Location, Location.id == Employee.location_id)
                .where(Employee.id.in_(employee_ids)),
                Employee,
                user,
            )
        )
    ).all()
    all_rules = await project_rules(session, user)

    holidays = (
        await session.scalars(
            tenant_scoped(
                select(Holiday).where(
                    Holiday.holiday_date >= start,
                    Holiday.holiday_date <= end,
                ),
                Holiday,
                user,
            )
        )
    ).all()

    chosen: set[tuple[uuid.UUID, uuid.UUID]] = set()
    if any(h.is_optional for h in holidays):
        chosen = {
            (employee_id, holiday_id)
            for employee_id, holiday_id in (
                await session.execute(
                    tenant_scoped(
                        select(
                            OptionalHolidaySelection.employee_id,
                            OptionalHolidaySelection.holiday_id,
                        ).where(
                            OptionalHolidaySelection.employee_id.in_(employee_ids),
                            OptionalHolidaySelection.holiday_id.in_(
                                [h.id for h in holidays if h.is_optional]
                            ),
                        ),
                        OptionalHolidaySelection,
                        user,
                    )
                )
            ).all()
        }

    result: dict[uuid.UUID, dict[date, Holiday]] = defaultdict(dict)
    for employee_id, location_id, state_code, legal_entity_id, project_id in places:
        rules = all_rules.get(project_id, []) if project_id else []
        for holiday in holidays:
            if holiday.is_optional:
                applies = (employee_id, holiday.id) in chosen and holiday_applies(
                    holiday,
                    state_code=state_code,
                    location_id=location_id,
                    legal_entity_id=legal_entity_id,
                    project_id=project_id,
                    rules=rules,
                    include_optional=True,
                )
            else:
                applies = holiday_applies(
                    holiday,
                    state_code=state_code,
                    location_id=location_id,
                    legal_entity_id=legal_entity_id,
                    project_id=project_id,
                    rules=rules,
                )
            if not applies:
                continue
            already = result[employee_id].get(holiday.holiday_date)
            if already is None or (holiday.is_paid and not already.is_paid):
                result[employee_id][holiday.holiday_date] = holiday
    return {employee_id: dict(result.get(employee_id, {})) for employee_id in employee_ids}
