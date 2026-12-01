"""Insurance card contracts (the ESIC & insurance tab of an employee's record)."""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.employee_insurance import InsuranceCardKind

__all__ = ["CARD_KIND_LABELS", "InsuranceCardRead", "InsuranceCardWrite"]

CARD_KIND_LABELS: dict[InsuranceCardKind, str] = {
    InsuranceCardKind.ESIC: "ESIC card",
    InsuranceCardKind.HEALTH: "Health insurance",
    InsuranceCardKind.ACCIDENT: "Personal accident",
    InsuranceCardKind.LIFE: "Term life",
    InsuranceCardKind.OTHER: "Other insurance",
}

#: What insurers print: letters and digits, with spaces and / - . _ ( ) between.
_NUMBER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9 ./_()\-]*[A-Za-z0-9)])?$")


class InsuranceCardWrite(BaseModel):
    """Every detail of one card, as HR saves it. The file travels beside it.

    An update replaces all of these, so a field left out is cleared.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: InsuranceCardKind
    insurer: str | None = Field(default=None, max_length=160)
    policy_number: str | None = Field(default=None, max_length=64)
    card_number: str | None = Field(default=None, max_length=64)
    #: The family member the card is for; none for the employee's own card.
    member_name: str | None = Field(default=None, max_length=255)
    sum_insured: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    valid_from: date | None = None
    valid_until: date | None = None
    remarks: str | None = Field(default=None, max_length=500)

    @field_validator(
        "insurer",
        "policy_number",
        "card_number",
        "member_name",
        "sum_insured",
        "remarks",
        mode="before",
    )
    @classmethod
    def _blank(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("policy_number", "card_number")
    @classmethod
    def _number(cls, value: str | None) -> str | None:
        if value is not None and not _NUMBER.match(value):
            raise ValueError("use letters and digits, with only spaces or / - . _ ( ) between them")
        return value

    @model_validator(mode="after")
    def _whole(self) -> InsuranceCardWrite:
        if self.valid_from and self.valid_until and self.valid_until < self.valid_from:
            raise ValueError("The card cannot expire before it starts.")
        if self.kind is InsuranceCardKind.ESIC:
            # One ESIC number, on the record, for payroll and the ESIC return.
            if self.insurer or self.policy_number or self.card_number or self.sum_insured:
                raise ValueError(
                    "An ESIC card uses the ESIC number on the record. Leave the insurer, "
                    "policy number, card number and sum insured empty."
                )
        elif not self.insurer:
            raise ValueError("Enter the insurer.")
        return self


class InsuranceCardRead(BaseModel):
    """A card as the person and HR see it. The storage key is never serialised."""

    id: uuid.UUID
    employee_id: uuid.UUID
    kind: InsuranceCardKind
    kind_label: str
    insurer: str | None
    policy_number: str | None
    card_number: str | None
    member_name: str | None
    sum_insured: Decimal | None
    valid_from: date | None
    valid_until: date | None
    is_expired: bool
    remarks: str | None
    has_file: bool
    file_mime_type: str | None
    file_size_bytes: int | None
    created_at: datetime
    updated_at: datetime
