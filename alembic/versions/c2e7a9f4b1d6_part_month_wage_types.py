"""Standard wage types a part month pro-rates: bonus, gratuity, provisions, typed PF/ESIC.

The standard set saved BONUS, GRATUITY, BONUS_PROVISION, GRATUITY_PROVISION and
the typed PF / ESIC amounts (PF_MANUAL, PF_ER_MANUAL, ESIC_MANUAL,
ESIC_ER_MANUAL) as "not pro-rated", so a short month paid them in full: CGB's
November 2026 register pro-rates them by days worked, as the rules do.

Only the wage type definitions change, with an audit row each, so a salary
revision entered from now on is saved pro-rated. A revision already saved keeps
the flags it was saved with - one payroll has paid on is history, and a month it
paid must recompute exactly as it was paid. From a chosen month those revisions
are pro-rated by an approved "proration" rule set (Payroll > Rule sets), which
names the wage types; nothing here changes what any month computes.

Revision ID: c2e7a9f4b1d6
Revises: a7d4e1c9b6f3
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

revision = "c2e7a9f4b1d6"
down_revision = "a7d4e1c9b6f3"
branch_labels = None
depends_on = None

_CODES = (
    "BONUS",
    "GRATUITY",
    "BONUS_PROVISION",
    "GRATUITY_PROVISION",
    "PF_MANUAL",
    "PF_ER_MANUAL",
    "ESIC_MANUAL",
    "ESIC_ER_MANUAL",
)
_IN = ", ".join(f"'{code}'" for code in _CODES)


def upgrade() -> None:
    op.execute(
        f"""
        WITH changed AS (
            UPDATE salary_components
               SET pro_rate_on_lop = true, updated_at = now()
             WHERE code IN ({_IN})
               AND pro_rate_on_lop = false
            RETURNING id, tenant_id, code
        )
        INSERT INTO audit_logs (
            id, tenant_id, created_at, updated_at, actor_user_id, actor_type, action,
            entity_type, entity_id, changes, summary
        )
        SELECT gen_random_uuid(), c.tenant_id, now(), now(), NULL, 'system', 'UPDATE',
               'salary_component', c.id,
               jsonb_build_object(
                   'code', c.code,
                   'pro_rate_on_lop', jsonb_build_array(false, true),
                   'standard_setup', true
               ),
               'Wage type ' || c.code || ' is pro-rated for unpaid days in salaries entered '
               || 'from now on (standard setup). Saved salaries keep their own setting.'
          FROM changed AS c
        """
    )


def downgrade() -> None:
    # The audit log is insert-only: its rows stay. Flags set back by hand after
    # the upgrade are indistinguishable, so only the standard codes are reverted.
    op.execute(
        f"""
        UPDATE salary_components
           SET pro_rate_on_lop = false, updated_at = now()
         WHERE code IN ({_IN})
           AND pro_rate_on_lop = true
        """
    )
