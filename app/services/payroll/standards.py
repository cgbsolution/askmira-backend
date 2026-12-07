"""AskMiraa's built-in payroll standards: what payroll applies with no version.

A standard applies to every workspace for periods ending on or after its date,
until the workspace's own rule-set version says otherwise. Months before it
recompute exactly as they were paid. These are AskMiraa's own defaults, not
statutory values, so they live here rather than in a rule set.

The payroll engine computes from the constants below, and `STANDARDS` lists
the same values for the Rule sets page, so what HR reads there is what payroll
does. A new standard goes into both: its constants and an entry in `STANDARDS`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

# ── Pay pro-rating ──────────────────────────────────────────────────────────
#: The standard pay pro-rating every workspace gets, with no version of its own,
#: for periods ending on or after `STANDARD_PRORATION_FROM`: bonus, gratuity,
#: their provisions and typed PF / ESIC are earned by the day like Basic, so a
#: short month pays its share, rounded as the salary structure rounds. A
#: workspace's own approved version replaces it from that version's date (an
#: empty `pro_rate_codes` turns it off). Earlier periods compute as they were
#: paid: the standard did not exist then.
STANDARD_PRORATION_CODES = (
    "BONUS",
    "GRATUITY",
    "BONUS_PROVISION",
    "GRATUITY_PROVISION",
    "PF_MANUAL",
    "PF_ER_MANUAL",
    "ESIC_MANUAL",
    "ESIC_ER_MANUAL",
)
STANDARD_PRORATION_ROUNDING = "structure"
STANDARD_PRORATION_FROM = date(2026, 11, 1)

# ── Employer PF: the admin and EDLI charges ─────────────────────────────────
#: The PF admin and EDLI charges (0.5% + 0.5%) the employer pays on top of its
#: 12% contribution, so employer PF is 13% of PF wages: 3,250 at the 25,000
#: ceiling, as CTC sheets and registers show it. Every workspace gets it for
#: periods ending on or after `STANDARD_PF_CHARGES_FROM`, with no PF version
#: saying otherwise; a PF version's own `employer_charges_rate` replaces it (0
#: turns it off). The charges sit in the payslip's employer PF and are kept
#: apart (`pf_employer_charges`): the PF return files the contribution alone.
STANDARD_PF_CHARGES_RATE = Decimal("1")
STANDARD_PF_CHARGES_FROM = date(2026, 11, 1)
PF_CHARGES_KEY = "employer_charges_rate"

# ── PF ceiling in a part month ──────────────────────────────────────────────
#: A part month's PF ceiling is its share of the full ceiling for every
#: workspace, for periods ending on or after this date: 25,000 x 20 / 30 days is
#: 16,666.67, so PF is 2,000 (12%) and 2,167 (13%), not the full month's 3,000
#: and 3,250. A PF version saying `prorate_wage_ceiling: false` keeps the full
#: ceiling. Read by `statutory.prorates_pf_ceiling`.
STANDARD_PF_CEILING_PRORATION_FROM = date(2026, 11, 1)
PF_CEILING_PRORATION_KEY = "prorate_wage_ceiling"


@dataclass(frozen=True, slots=True)
class PayrollStandard:
    """One built-in standard, as the Rule sets page lists it."""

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
    #: A version of `rule_type` that sets any of these keys replaces the
    #: standard. Empty: any version of the type replaces it, whatever it says.
    keys: tuple[str, ...] = field(default_factory=tuple)


STANDARDS: tuple[PayrollStandard, ...] = (
    PayrollStandard(
        code="pay_pro_rating",
        rule_type="proration",
        title="Pay pro-rating for unpaid days",
        effective_from=STANDARD_PRORATION_FROM,
        added_on=date(2026, 12, 4),
        rules={
            "pro_rate_codes": list(STANDARD_PRORATION_CODES),
            "rounding": STANDARD_PRORATION_ROUNDING,
        },
        summary=(
            "A short month pays bonus, gratuity, their provisions and typed PF/ESIC their "
            "share for the days paid, whatever each salary saved, and rounds pro-rated pay as "
            "the salary structure rounds (usually whole rupees)."
        ),
        before=(
            "Wage types saved as not pro-rated (bonus, gratuity, typed PF/ESIC) were paid in "
            "full in a short month, and pro-rated pay kept paise."
        ),
        after="They are paid for the days paid, rounded to the rupee like the salary register.",
        example="Bonus 1,735 for 23 of 30 days pays 1,330, not 1,735.",
        change=(
            "Enter a Pay pro-rating version: its wage types and rounding replace the standard "
            "from its date. An empty pro_rate_codes list with paise rounding turns it off."
        ),
    ),
    PayrollStandard(
        code="pf_employer_charges",
        rule_type="pf",
        title="Employer PF 13%: the admin and EDLI charges",
        effective_from=STANDARD_PF_CHARGES_FROM,
        added_on=date(2026, 12, 7),
        rules={PF_CHARGES_KEY: int(STANDARD_PF_CHARGES_RATE)},
        summary=(
            "Employer PF on payslips and the salary register is the PF version's employer rate "
            "plus 1% admin and EDLI charges on the same PF wages: 12% + 1% = 13%. The PF "
            "return (ECR) still files the 12% contribution alone."
        ),
        before="Employer PF was 12% of PF wages: 3,000 at a 25,000 ceiling.",
        after="Employer PF is 13% of PF wages, rounded up to the rupee: 3,250 at a 25,000 ceiling.",
        example="Basic 25,833 (above the ceiling): PF 3,000, employer PF 3,250, ECR 3,000.",
        change=(
            f"Enter a PF version with {PF_CHARGES_KEY}: another rate in %, or 0 to add nothing."
        ),
        keys=(PF_CHARGES_KEY,),
    ),
    PayrollStandard(
        code="pf_ceiling_part_month",
        rule_type="pf",
        title="PF in a part month: the ceiling is pro-rated for the days paid",
        effective_from=STANDARD_PF_CEILING_PRORATION_FROM,
        added_on=date(2026, 12, 7),
        rules={PF_CEILING_PRORATION_KEY: True},
        summary=(
            "Someone paid for part of the month has PF on their share of the PF ceiling. "
            "Payslips, the salary register and the PF return (ECR) all use it, and a PF typed on "
            "the Salary master is pro-rated the same way."
        ),
        before="A part month above the ceiling paid PF on the full ceiling: 3,000 and 3,250.",
        after="It pays PF on the ceiling's share for the days paid.",
        example="20 of 30 days of a 25,000 ceiling is 16,666.67: PF 2,000, employer PF 2,167.",
        change=(
            f"Enter a PF version with {PF_CEILING_PRORATION_KEY}: false to keep the full ceiling; "
            "add statutory_wage_ceiling to never pro-rate below that floor."
        ),
        keys=(PF_CEILING_PRORATION_KEY,),
    ),
)
