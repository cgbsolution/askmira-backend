"""A shift for everyone on a project, from a date.

`project_shifts` says which shift a project's people work (its hours and off
days) unless they have a shift or roster of their own: person, then project,
then company, then the workspace default. The row in force is the latest one
started; a null shift goes back to the company's work week. Empty to begin
with, so nobody's shift changes until HR sets one.

Revision ID: e8b4c6a2d9f1
Revises: d3a7f1c5e9b2
Create Date: 2026-11-30
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "e8b4c6a2d9f1"
down_revision = "d3a7f1c5e9b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    uuid = postgresql.UUID(as_uuid=True)
    op.create_table(
        "project_shifts",
        sa.Column("id", uuid, primary_key=True),
        sa.Column(
            "tenant_id", uuid, sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "project_id",
            uuid,
            sa.ForeignKey("projects.id", ondelete="CASCADE", name="fk_project_shifts_project_id"),
            nullable=False,
        ),
        sa.Column(
            "shift_id",
            uuid,
            sa.ForeignKey("shifts.id", ondelete="RESTRICT", name="fk_project_shifts_shift_id"),
            nullable=True,
        ),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint(
            "tenant_id", "project_id", "effective_from", name="uq_project_shifts_project_from"
        ),
    )
    op.create_index("ix_project_shifts_tenant_id", "project_shifts", ["tenant_id"])
    op.create_index("ix_project_shifts_project_id", "project_shifts", ["project_id"])


def downgrade() -> None:
    op.drop_table("project_shifts")
