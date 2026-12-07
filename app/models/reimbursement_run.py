"""Reimbursement runs: claims paid on their own, never with salary.

A payroll run pays salary only. What the company owes its people back for money
they spent is paid in a reimbursement run instead, one per company and month:

- verified salary-reimbursement bills (fuel, phone, medical) up to the entitlement,
- approved expense claims, at cost,
- approved Expense Genie claims, when the workspace pays them (Payroll setup),
- the balance of a trip that cost more than its travel advance.

Its lifecycle reads like a payroll run's, and approval is the lock:

    DRAFT ─collect─▶ PENDING_REVIEW ─approve & lock─▶ APPROVED ─mark paid─▶ PAID
                  ▲         │
                  └─collect again

Collecting reads what is due and writes one line per claim; it can be repeated
until approval. Approval is signed off by somebody other than whoever collected
it, and marks every claim on the run paid by it, so no other run or settlement
pays it again. Until then the run can be deleted outright.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDMixin


class ReimbursementRunStatus(str, enum.Enum):
    DRAFT = "draft"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    PAID = "paid"


#: Statuses in which the run is still open: collected again or deleted.
OPEN_REIMBURSEMENT_STATUSES = ("draft", "pending_review")


class ReimbursementRun(Base, UUIDMixin, TenantMixin, TimestampMixin):
    __tablename__ = "reimbursement_runs"
    __table_args__ = (
        # One open run per company and month: two would collect the same claims.
        # Once it is locked another can be opened, for claims approved since.
        Index(
            "uq_reimbursement_run_open_period",
            "tenant_id",
            "legal_entity_id",
            "period_year",
            "period_month",
            unique=True,
            postgresql_where=text("status IN ('draft', 'pending_review')"),
        ),
        CheckConstraint(
            "status IN ('draft', 'pending_review', 'approved', 'paid')",
            name="ck_reimbursement_runs_status",
        ),
        CheckConstraint("period_month BETWEEN 1 AND 12", name="ck_reimbursement_runs_month"),
    )

    legal_entity_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey(
            "legal_entities.id", ondelete="RESTRICT", name="fk_reimbursement_runs_legal_entity_id"
        ),
        nullable=False,
        index=True,
    )
    period_year: Mapped[int] = mapped_column(Integer, nullable=False)
    period_month: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The value of a `ReimbursementRunStatus`.
    status: Mapped[str] = mapped_column(
        String(16), default="draft", server_default="draft", nullable=False
    )
    payment_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    employee_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    item_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(16, 2), default=0, server_default="0", nullable=False
    )
    #: What each source said when the run was last collected:
    #: [{"key", "label", "status", "message", "item_count"}].
    source_reports: Mapped[list] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    #: Items a source left out and why: [{"key", "label", "message"}].
    notices: Mapped[list] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )

    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL", name="fk_reimbursement_runs_created_by"),
        nullable=True,
    )
    collected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Maker-checker: whoever collected the run cannot approve it.
    collected_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL", name="fk_reimbursement_runs_collected_by"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL", name="fk_reimbursement_runs_approved_by"),
        nullable=True,
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL", name="fk_reimbursement_runs_paid_by"),
        nullable=True,
    )

    @property
    def run_status(self) -> ReimbursementRunStatus:
        return ReimbursementRunStatus(self.status)

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_REIMBURSEMENT_STATUSES


class ReimbursementRunLine(Base, UUIDMixin, TenantMixin, TimestampMixin):
    """One claim on a reimbursement run: who is paid, how much, and the record it pays."""

    __tablename__ = "reimbursement_run_lines"
    __table_args__ = (
        # A claim is on a run once.
        UniqueConstraint(
            "run_id", "source_type", "source_id", name="uq_reimbursement_run_line_source"
        ),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey(
            "reimbursement_runs.id", ondelete="CASCADE", name="fk_reimbursement_run_lines_run_id"
        ),
        nullable=False,
        index=True,
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey(
            "employees.id", ondelete="RESTRICT", name="fk_reimbursement_run_lines_employee_id"
        ),
        nullable=False,
        index=True,
    )
    #: The source's key: reimbursements, expense_claims, expense_genie_claims, advance_refunds.
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    #: Why this amount, in a sentence (the claim, the bill, the entitlement left).
    basis: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The record paid: reimbursement_claim, expense_claim, expense_genie_claim, advance_refund.
    source_type: Mapped[str] = mapped_column(String(40), nullable=False)
    source_id: Mapped[str] = mapped_column(String(128), nullable=False)
    #: The source's own details, as the collector gave them (Expense Genie's title, amount).
    source: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )
