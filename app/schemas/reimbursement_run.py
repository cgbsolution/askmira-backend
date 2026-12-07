"""Reimbursement run contracts: claims paid on their own, apart from salary.

Money crosses the wire as strings (`Money`), never as JSON numbers.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from pydantic import BaseModel, Field

from app.models.reimbursement_run import ReimbursementRunStatus
from app.schemas.payroll import Money
from app.schemas.payroll_run import InputNoticeRead, InputSourceRead


class ReimbursementRunCreate(BaseModel):
    legal_entity_id: uuid.UUID
    period_year: int = Field(ge=2000, le=2100)
    period_month: int = Field(ge=1, le=12)


class ReimbursementRunMarkPaid(BaseModel):
    payment_date: date | None = None


class ReimbursementRunRead(BaseModel):
    id: uuid.UUID
    legal_entity_id: uuid.UUID
    legal_entity_name: str | None = None
    period_year: int
    period_month: int
    status: ReimbursementRunStatus
    payment_date: date | None
    employee_count: int
    item_count: int
    total_amount: Money
    sources: list[InputSourceRead]
    notices: list[InputNoticeRead]
    created_at: datetime
    created_by_name: str | None = None
    collected_at: datetime | None
    collected_by_user_id: uuid.UUID | None
    collected_by_name: str | None = None
    approved_at: datetime | None
    approved_by_name: str | None = None
    paid_at: datetime | None
    paid_by_name: str | None = None


class ReimbursementRunLineRead(BaseModel):
    id: uuid.UUID
    employee_id: uuid.UUID
    employee_code: str | None = None
    employee_name: str | None = None
    provider: str
    #: The source's label: "Salary reimbursements", "Expense reimbursements", …
    source_label: str
    code: str
    name: str
    amount: Money
    basis: str | None
    source_type: str
    source_id: str


class ReimbursementRunEmployeeRead(BaseModel):
    """One person on the run: what they are paid back, and their salary account."""

    employee_id: uuid.UUID
    employee_code: str | None = None
    employee_name: str | None = None
    item_count: int
    total: Money
    bank_name: str | None = None
    bank_account: str | None = None
    bank_ifsc: str | None = None


class ReimbursementRunDetailRead(BaseModel):
    run: ReimbursementRunRead
    employees: list[ReimbursementRunEmployeeRead]
    lines: list[ReimbursementRunLineRead]
