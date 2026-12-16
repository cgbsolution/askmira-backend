"""Payroll run, payslip, rule-set and salary-overview contracts.

Money and day quantities cross the wire as strings (`Money`), never as JSON
numbers: a payroll figure must survive the round trip to the browser exactly.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.payroll import (
    CalculationType,
    ComponentType,
    PayrollRunStatus,
    PayrollRunType,
)
from app.schemas.payroll import EmployeeSalaryComponentRead, Money

# ── Runs ────────────────────────────────────────────────────────────────────


class PayrollRunCreate(BaseModel):
    legal_entity_id: uuid.UUID
    period_year: int = Field(ge=2000, le=2100)
    period_month: int = Field(ge=1, le=12)
    payment_date: date | None = None
    run_type: PayrollRunType = PayrollRunType.REGULAR
    #: Off-cycle, bonus and arrear runs only: who the run pays.
    employee_ids: list[uuid.UUID] = Field(default_factory=list, max_length=5000)
    #: Off-cycle, bonus and arrear runs only: which input sources it draws on.
    #: Empty uses the run type's default.
    included_sources: list[str] = Field(default_factory=list, max_length=20)
    reason: str | None = Field(default=None, max_length=1000)


class PayrollSettingsRead(BaseModel):
    """The workspace's payroll choices (`services/payroll/payroll_settings.py`)."""

    #: Approved Expense Genie claims are paid in AskMiraa's reimbursement run.
    pay_expense_genie_claims: bool = True


class PayrollSettingsUpdate(BaseModel):
    """Only what is sent changes."""

    pay_expense_genie_claims: bool | None = None


class InputSourceOptionRead(BaseModel):
    """An input source a supplementary run can draw on."""

    key: str
    label: str


class VarianceAcknowledge(BaseModel):
    """Why a swing in someone's net pay is right. Required, and kept."""

    note: str = Field(min_length=3, max_length=1000)

    @field_validator("note")
    @classmethod
    def _meaningful(cls, value: str) -> str:
        stripped = value.strip()
        if len(stripped) < 3:
            raise ValueError("Say why this change in net pay is correct")
        return stripped


class VarianceBulkAcknowledge(VarianceAcknowledge):
    """One note for several flagged payslips on the same run."""

    employee_ids: list[uuid.UUID] = Field(min_length=1, max_length=5000)


class RunCancel(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class RunUnlock(BaseModel):
    #: Why the locked run is being reopened. On the run and in the audit log.
    reason: str = Field(min_length=3, max_length=1000)


class RunMarkPaid(BaseModel):
    payment_date: date | None = None


class DeductionCeilingRead(BaseModel):
    """Deductions that alone pass the legal ceiling (Payment of Wages / Code on Wages)."""

    wages: str
    deductions: str
    share_percent: str
    ceiling_percent: str
    ceiling: str


class VarianceFlagRead(BaseModel):
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str | None = None
    #: Null when the flag is only about the deductions ceiling.
    previous_net: str | None = None
    current_net: str
    change_percent: str | None = None
    #: Days of the period before joining or after leaving — the usual reason a
    #: joining or leaving month swings net pay.
    not_employed_days: str = "0"
    deduction_ceiling: DeductionCeilingRead | None = None
    acknowledged: bool = False
    acknowledged_by_user_id: uuid.UUID | None = None
    acknowledged_by_name: str | None = None
    acknowledged_at: datetime | None = None
    note: str | None = None


class InputSourceRead(BaseModel):
    key: str
    label: str
    # included | nothing_due | not_available | blocked | switched_off
    status: str
    message: str
    item_count: int = 0


class InputNoticeRead(BaseModel):
    key: str
    label: str
    message: str


#: `computed`: AskMiraa worked the run out. `imported`: loaded as paid by the
#: previous payroll (factoHR), figures as paid there and never recomputed.
RunOrigin = Literal["computed", "imported"]


class RunImportSummaryRead(BaseModel):
    """Where an imported run came from. Null on a run AskMiraa computed."""

    system: str
    files: list[str] = Field(default_factory=list)
    imported_at: datetime | None = None
    imported_by_name: str | None = None


class PayslipImportSummaryRead(BaseModel):
    """Where an imported payslip came from: the register file, sheet and row(s)."""

    system: str
    file: str | None = None
    sheet: str | None = None
    rows: list[int] = Field(default_factory=list)
    #: The register's STATUS for the person that month (Active, Hold, F&F Paid…).
    status: str | None = None
    #: The register's Client (or, from Feb 2025, Project) text, as typed there.
    client: str | None = None
    #: Every pay cell of the register row(s), header → value as typed. On the
    #: full payslip read only; never an identifier (PAN, UAN, bank…).
    cells: dict[str, str] | None = None


class PayrollRunRead(BaseModel):
    id: uuid.UUID
    legal_entity_id: uuid.UUID
    legal_entity_name: str | None
    period_year: int
    period_month: int
    effective_date: date
    payment_date: date | None
    run_type: PayrollRunType
    status: PayrollRunStatus

    employee_count: int
    total_gross: Money
    total_deductions: Money
    total_net: Money
    total_employer_cost: Money

    variance_flags: list[VarianceFlagRead]
    unacknowledged_variances: int
    review_flags: list[str]
    input_sources: list[InputSourceRead]
    input_notices: list[InputNoticeRead]
    rule_set_snapshot: dict[str, str]
    error_log: str | None

    processed_at: datetime | None
    computed_by_user_id: uuid.UUID | None
    computed_by_name: str | None
    approved_by_user_id: uuid.UUID | None
    approved_by_name: str | None
    approved_at: datetime | None
    published_at: datetime | None
    published_by_name: str | None
    paid_at: datetime | None
    paid_by_name: str | None
    #: A run discarded before approval: when, by whom and why.
    cancelled_at: datetime | None = None
    cancelled_by_name: str | None = None
    cancel_reason: str | None = None
    created_at: datetime
    #: Off-cycle, bonus and arrear runs: who and what they pay, and why.
    employee_scope: list[uuid.UUID] = Field(default_factory=list)
    included_sources: list[str] | None = None
    reason: str | None = None

    # False only for an imported month, which was locked on import. Whoever
    # computed a run may approve it.
    caller_may_approve: bool

    #: The last time an admin reopened this run after it was locked, and why.
    unlocked_at: datetime | None = None
    unlocked_by_name: str | None = None
    unlock_reason: str | None = None
    unlock_count: int = 0
    #: Whether the caller is an admin, who alone may unlock a locked run.
    caller_may_unlock: bool = False
    #: On a single locked run: why it cannot be unlocked; empty when it can.
    #: Not worked out for lists of runs, nor for a run that is not locked.
    unlock_blockers: list[str] = Field(default_factory=list)

    origin: RunOrigin = "computed"
    import_summary: RunImportSummaryRead | None = None


# ── Payslips ────────────────────────────────────────────────────────────────


class PayslipLineRead(BaseModel):
    code: str
    name: str
    type: str
    amount: Money
    basis: str
    rule_set_id: str | None = None


class PayslipInputLineRead(BaseModel):
    provider: str
    code: str
    name: str
    kind: str
    amount: Money
    requested: Money
    taxable_amount: Money
    basis: str
    source: dict[str, Any]
    skipped: bool
    recovery: dict[str, Any] | None = None


class RuleSetUsedRead(BaseModel):
    id: uuid.UUID
    rule_type: str
    jurisdiction: str
    version: int
    effective_from: date
    effective_to: date | None
    approved_at: datetime | None
    source_reference: str | None


class PayslipSalaryRead(BaseModel):
    id: uuid.UUID
    structure_name: str | None
    ctc_annual: Money
    #: The CTC less the sales incentive: what payroll pays from, a year.
    fixed_ctc_annual: Money
    #: In the CTC, paid when earned through Adjustments, never by the payroll run.
    sales_incentive_annual: Money | None = None
    effective_from: date


class PayslipSheetLineRead(BaseModel):
    name: str
    amount: Money


class PayslipSheetFactRead(BaseModel):
    label: str
    value: str


class PayslipSheetEarningRead(BaseModel):
    """An earnings row: the full-month rate, any arrears, and what was paid."""

    name: str
    actual: Money | None
    arrears: Money | None
    amount: Money


class PayslipSheetRead(BaseModel):
    """The payslip as its PDF prints it (factoHR's layout): the same details and lines."""

    company_name: str
    company_address: str | None
    #: The paying company's logo, else the workspace's.
    logo_url: str | None
    title: str
    reference: str
    left_facts: list[PayslipSheetFactRead]
    right_facts: list[PayslipSheetFactRead]
    payable_days: str
    net_paid_days: str
    earnings: list[PayslipSheetEarningRead]
    deductions: list[PayslipSheetLineRead]
    total_actual: Money
    total_arrears: Money
    total_earnings: Money
    total_deductions: Money
    net_pay: Money
    net_pay_in_words: str
    payment_mode: str | None


class PayslipRead(BaseModel):
    """One payslip with its full computation trace."""

    id: uuid.UUID
    run_id: uuid.UUID
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    designation: str | None
    legal_entity_name: str | None
    period_year: int
    period_month: int
    run_type: PayrollRunType
    run_status: PayrollRunStatus
    effective_date: date
    payment_date: date | None
    is_published: bool
    published_at: datetime | None
    #: An off-cycle top-up for a month the regular run already paid.
    is_supplementary: bool = False

    working_days: Money
    paid_days: Money
    lop_days: Money
    #: Before joining or after leaving; unpaid, and not an absence.
    not_employed_days: Money

    gross_earnings: Money
    other_earnings: Money
    total_deductions: Money
    net_pay: Money
    employer_cost: Money

    pf_wage_base: Money
    esi_wage_base: Money
    pf_employee: Money
    pf_employer: Money
    esi_employee: Money
    esi_employer: Money
    professional_tax: Money
    lwf_employee: Money
    lwf_employer: Money
    vpf: Money
    tds: Money

    review_flags: list[str]
    lines: list[PayslipLineRead]
    input_lines: list[PayslipInputLineRead]
    tds_working: dict[str, Any] | None
    tds_note: str
    rule_sets: list[RuleSetUsedRead]
    salary: PayslipSalaryRead | None

    #: The run's origin: an imported payslip shows figures as paid on factoHR.
    origin: RunOrigin = "computed"
    import_summary: PayslipImportSummaryRead | None = None

    #: The payslip as printed; None when its lines do not add up (`sheet_error` says why).
    sheet: PayslipSheetRead | None = None
    sheet_error: str | None = None


class PayslipSummaryRead(BaseModel):
    id: uuid.UUID
    run_id: uuid.UUID
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    period_year: int
    period_month: int
    run_type: PayrollRunType
    run_status: PayrollRunStatus
    gross_earnings: Money
    other_earnings: Money
    total_deductions: Money
    tds: Money
    net_pay: Money
    is_published: bool
    published_at: datetime | None

    origin: RunOrigin = "computed"
    import_summary: PayslipImportSummaryRead | None = None


class RegisterRowRead(BaseModel):
    payslip_id: uuid.UUID
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    #: The project they were on when the run was computed (a client's, or Internal).
    #: On an imported payslip, only the project the register named: never today's.
    project_id: uuid.UUID | None = None
    project_name: str | None = None
    #: Imported payslips whose register account matched no AskMiraa project: the
    #: Client/Project text as the register had it. Null otherwise.
    register_client: str | None = None
    working_days: Money
    paid_days: Money
    lop_days: Money
    not_employed_days: Money
    gross_earnings: Money
    other_earnings: Money
    pf_employee: Money
    esi_employee: Money
    professional_tax: Money
    lwf_employee: Money
    vpf: Money
    tds: Money
    other_deductions: Money
    total_deductions: Money
    net_pay: Money
    employer_cost: Money
    review_flags: list[str]
    skipped_recoveries: int
    has_variance: bool


class RegisterRead(BaseModel):
    run: PayrollRunRead
    rows: list[RegisterRowRead]
    totals: dict[str, Money]


# ── Rule sets ───────────────────────────────────────────────────────────────

RuleType = Literal[
    "pf",
    "esi",
    "professional_tax",
    "tds",
    "gratuity",
    "bonus",
    "labour_welfare_fund",
    "tds_non_salary",
    "wage_deductions",
    # Wage types pro-rated for unpaid days from its date, and their rounding.
    "proration",
]


class RuleSetCreate(BaseModel):
    """A new effective-dated version. Enters unapproved; an existing row is never edited."""

    rule_type: RuleType
    jurisdiction: str = Field(min_length=2, max_length=8, pattern=r"^[A-Z]{2,8}$")
    effective_from: date
    rules: dict[str, Any] = Field(min_length=1)
    source_reference: str = Field(min_length=3, max_length=512)
    notes: str | None = Field(default=None, max_length=4000)


class RuleSetApprove(BaseModel):
    """The approver's attestation. The screen states what it means before this is sent."""

    attest: bool


class RuleSetRead(BaseModel):
    id: uuid.UUID
    rule_type: str
    jurisdiction: str
    version: int
    effective_from: date
    effective_to: date | None
    rules: dict[str, Any]
    source_reference: str | None
    notes: str | None
    is_approved: bool
    approved_at: datetime | None
    approved_by_user_id: uuid.UUID | None
    approved_by_name: str | None
    created_by_user_id: uuid.UUID | None
    created_by_name: str | None
    created_at: datetime
    caller_may_approve: bool


class RuleStandardRead(BaseModel):
    """A built-in payroll standard, and whether this workspace is on it."""

    code: str
    #: The rule-set type whose versions can replace it.
    rule_type: str
    title: str
    #: Applies to periods ending on or after this date.
    effective_from: date
    #: When AskMiraa started applying it.
    added_on: date
    #: What a version would say to the same effect.
    rules: dict[str, Any]
    summary: str
    before: str
    after: str
    example: str
    change: str
    #: A version setting any of these replaces it; empty: any version of the type.
    keys: list[str]
    #: "replaced": the workspace's own version of `rule_type` in force replaces it.
    status: Literal["in_force", "replaced"]
    replaced_by_id: uuid.UUID | None = None
    replaced_by_version: int | None = None
    replaced_by_effective_from: date | None = None
    replaced_by_approved: bool | None = None


# ── Salaries ────────────────────────────────────────────────────────────────


class SalaryRecordRead(BaseModel):
    """One row of an employee's effective-dated salary series."""

    id: uuid.UUID
    employee_id: uuid.UUID
    structure_id: uuid.UUID
    structure_name: str | None
    ctc_annual: Money
    currency: str
    effective_from: date
    effective_to: date | None
    revision_reason: str | None
    components: list[EmployeeSalaryComponentRead]


class SalaryOverviewRead(BaseModel):
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    designation: str | None
    status: str
    work_email: str | None = None
    photo_url: str | None = None
    current_salary: SalaryRecordRead | None


class StructureComponentDetailRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    component_code: str
    component_name: str
    component_type: ComponentType
    calculation_type: CalculationType
    value: Money | None
    base_component_code: str | None
    formula: str | None
    override_value: Money | None
    override_formula: str | None
    override_base_component_code: str | None
    counts_toward_pf: bool
    counts_toward_esi: bool
    part_of_ctc: bool
    display_order: int


class SalaryStructureDetailRead(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    effective_from: date
    effective_to: date | None
    applicable_grades: list[str]
    applicable_locations: list[str]
    rounding_mode: str
    rounding_precision: int
    active: bool
    components: list[StructureComponentDetailRead]


__all__ = [
    "Decimal",
    "InputNoticeRead",
    "InputSourceOptionRead",
    "InputSourceRead",
    "PayrollRunCreate",
    "PayrollRunRead",
    "PayslipImportSummaryRead",
    "PayslipInputLineRead",
    "PayslipLineRead",
    "PayslipRead",
    "PayslipSalaryRead",
    "PayslipSummaryRead",
    "RegisterRead",
    "RegisterRowRead",
    "RuleSetApprove",
    "RuleSetCreate",
    "RuleSetRead",
    "RuleSetUsedRead",
    "RuleStandardRead",
    "RunImportSummaryRead",
    "RunMarkPaid",
    "RunOrigin",
    "SalaryOverviewRead",
    "SalaryRecordRead",
    "SalaryStructureDetailRead",
    "StructureComponentDetailRead",
    "VarianceAcknowledge",
    "VarianceFlagRead",
]
