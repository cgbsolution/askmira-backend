"""When a product standard starts applying to every workspace.

These are rollout dates of AskMiraa's own defaults, not statutory values: each
standard applies to periods ending on or after its date unless a workspace's
own rule-set version says otherwise, and months before it recompute exactly as
they were paid.
"""

from __future__ import annotations

from datetime import date

#: A part month's PF ceiling is its share of the full ceiling for every
#: workspace, for periods ending on or after this date: 25,000 x 20 / 30 days is
#: 16,666.67, so PF is 2,000 (12%) and 2,167 (13%), not the full month's 3,000
#: and 3,250. A PF version saying `prorate_wage_ceiling: false` keeps the full
#: ceiling. Read by `statutory.prorates_pf_ceiling`.
STANDARD_PF_CEILING_PRORATION_FROM = date(2026, 11, 1)
