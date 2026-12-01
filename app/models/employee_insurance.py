"""A person's insurance cards: the ESIC card and any policy that covers them.

HR and admins add and change these; the person only sees them. The ESIC number
itself is not here: it stays on `employees.esi_number`, where payroll and the
ESIC return read it, so there is one number and not two that can disagree. An
ESIC card row is the card's file and dates.

A family member's card belongs to the employee it came through, with that
person's name in `member_name`.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDMixin


class InsuranceCardKind(str, enum.Enum):
    ESIC = "esic"
    HEALTH = "health"
    ACCIDENT = "accident"
    LIFE = "life"
    OTHER = "other"


class EmployeeInsuranceCard(Base, UUIDMixin, TenantMixin, TimestampMixin):
    __tablename__ = "employee_insurance_cards"
    __table_args__ = (
        CheckConstraint(
            "valid_until IS NULL OR valid_from IS NULL OR valid_until >= valid_from",
            name="ck_employee_insurance_card_dates",
        ),
    )

    employee_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey(
            "employees.id", ondelete="CASCADE", name="fk_employee_insurance_cards_employee_id"
        ),
        nullable=False,
        index=True,
    )
    #: An `InsuranceCardKind` value.
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    insurer: Mapped[str | None] = mapped_column(String(160), nullable=True)
    policy_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The member or card number printed on the card. Never set for an ESIC card.
    card_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The family member the card is for. Null: the employee.
    member_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sum_insured: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    valid_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    remarks: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: The card itself, in managed storage: a generated key, never a URL.
    file_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    file_mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    file_size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)

    added_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey(
            "users.id", ondelete="SET NULL", name="fk_employee_insurance_cards_added_by_user_id"
        ),
        nullable=True,
    )
