"""Joining forms: templates HR keeps and forms sent to new joiners by email.

`joining_form_templates` holds each workspace's joining forms (the standard one
is installed the first time HR opens them). `joining_form_requests` is one
form sent to one person: a copy of its fields, the SHA-256 of the link's token,
the people copied on the answers, and once sent back the answers (encrypted at
rest) and the storage keys of the documents.

Additive only.

Revision ID: c5e9a3f7b1d4
Revises: b7e2d4f9a1c6
Create Date: 2026-11-28
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "c5e9a3f7b1d4"
down_revision = "b7e2d4f9a1c6"
branch_labels = None
depends_on = None


def _uuid(name: str, target: str | None = None, *, ondelete: str = "SET NULL", **kw) -> sa.Column:
    if target is None:
        return sa.Column(name, postgresql.UUID(as_uuid=True), **kw)
    return sa.Column(
        name, postgresql.UUID(as_uuid=True), sa.ForeignKey(target, ondelete=ondelete), **kw
    )


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "joining_form_templates",
        _uuid("id", primary_key=True),
        _uuid("tenant_id", "tenants.id", ondelete="CASCADE", nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("intro", sa.Text(), nullable=True),
        sa.Column(
            "fields",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        _uuid("created_by_user_id", "users.id", nullable=True),
        *_timestamps(),
    )
    op.create_index("ix_joining_form_templates_tenant_id", "joining_form_templates", ["tenant_id"])

    op.create_table(
        "joining_form_requests",
        _uuid("id", primary_key=True),
        _uuid("tenant_id", "tenants.id", ondelete="CASCADE", nullable=False),
        _uuid("template_id", "joining_form_templates.id", nullable=True),
        sa.Column("form_name", sa.String(160), nullable=False),
        sa.Column("intro", sa.Text(), nullable=True),
        sa.Column(
            "fields",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("candidate_name", sa.String(255), nullable=True),
        sa.Column("candidate_email", sa.String(320), nullable=False),
        sa.Column("candidate_code", sa.String(32), nullable=True),
        sa.Column(
            "cc_emails",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("answers", sa.Text(), nullable=True),
        sa.Column(
            "files",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        _uuid("employee_id", "employees.id", nullable=True),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=True),
        _uuid("sent_by_user_id", "users.id", nullable=True),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("send_count", sa.Integer(), server_default=sa.text("1"), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("token_hash", name="uq_joining_form_requests_token_hash"),
    )
    op.create_index("ix_joining_form_requests_tenant_id", "joining_form_requests", ["tenant_id"])
    op.create_index("ix_joining_form_requests_status", "joining_form_requests", ["status"])
    op.create_index(
        "ix_joining_form_requests_tenant_email",
        "joining_form_requests",
        ["tenant_id", "candidate_email"],
    )


def downgrade() -> None:
    op.drop_table("joining_form_requests")
    op.drop_table("joining_form_templates")
