"""National, state and own holidays, switched on or off for each project.

`project_holiday_rules` holds the three switches with the date they start, so
state and project decide together which holidays somebody gets. A project with
no row has all three on, as before.

A project that kept its own calendar (`projects.own_holidays_from`) gets the
same thing as a row: national and state off, its own on, from that date. The
old column stays, unread, so the release before this one keeps working while
this one is deployed.

Revision ID: f1c9a5e3b7d2
Revises: e8b4c6a2d9f1
Create Date: 2026-11-30
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "f1c9a5e3b7d2"
down_revision = "e8b4c6a2d9f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    uuid = postgresql.UUID(as_uuid=True)
    op.create_table(
        "project_holiday_rules",
        sa.Column("id", uuid, primary_key=True),
        sa.Column(
            "tenant_id", uuid, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "project_id",
            uuid,
            sa.ForeignKey(
                "projects.id", ondelete="CASCADE", name="fk_project_holiday_rules_project_id"
            ),
            nullable=False,
        ),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("national_on", sa.Boolean(), nullable=False),
        sa.Column("state_on", sa.Boolean(), nullable=False),
        sa.Column("own_on", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint(
            "tenant_id", "project_id", "effective_from", name="uq_project_holiday_rules_from"
        ),
    )
    op.create_index("ix_project_holiday_rules_tenant_id", "project_holiday_rules", ["tenant_id"])
    op.create_index("ix_project_holiday_rules_project_id", "project_holiday_rules", ["project_id"])
    op.execute(
        "INSERT INTO project_holiday_rules "
        "(id, tenant_id, project_id, effective_from, national_on, state_on, own_on) "
        "SELECT gen_random_uuid(), tenant_id, id, own_holidays_from, false, false, true "
        "FROM projects WHERE own_holidays_from IS NOT NULL"
    )


def downgrade() -> None:
    # Back to the one switch: set only where the latest rule means the same.
    op.execute("UPDATE projects SET own_holidays_from = NULL")
    op.execute(
        "UPDATE projects SET own_holidays_from = latest.effective_from FROM ("
        "SELECT DISTINCT ON (project_id) project_id, effective_from, national_on, state_on, own_on "
        "FROM project_holiday_rules ORDER BY project_id, effective_from DESC) AS latest "
        "WHERE latest.project_id = projects.id "
        "AND NOT latest.national_on AND NOT latest.state_on AND latest.own_on"
    )
    op.drop_table("project_holiday_rules")
