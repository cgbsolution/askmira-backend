"""Onboarding checklists: split HR card task into ID card and Business card

Revision ID: e5f9c3b2d7a1
Revises: d4e8b2a1c6f9
Create Date: 2026-12-24

Replaces the single HR task "Issue ID card and access card" in existing
onboarding checklist templates with two selectable tasks:
- "Issue ID card" (in-place update so existing `onboarding_tasks` links stay valid)
- "Issue business card" (inserted right after it, inheriting the HR owner)
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e5f9c3b2d7a1"
down_revision: str | None = "d4e8b2a1c6f9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_TITLE = "Issue ID card and access card"
OLD_DESC = "Photo ID and building access ready on the joining day."
ID_CARD_TITLE = "Issue ID card"
ID_CARD_DESC = "Photo ID card ready on the joining day."
BIZ_CARD_TITLE = "Issue business card"
BIZ_CARD_DESC = "Business card ordered and ready for the new joiner."


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            """
            SELECT id, tenant_id, template_id, owner_user_id, due_offset_days, sort_order
            FROM onboarding_template_tasks
            WHERE title = :old_title AND owner_type::text = 'HR'
            ORDER BY template_id, sort_order
            """
        ),
        {"old_title": OLD_TITLE},
    ).mappings().all()

    for row in rows:
        has_biz = conn.execute(
            sa.text(
                """
                SELECT 1
                FROM onboarding_template_tasks
                WHERE template_id = :template_id
                  AND owner_type::text = 'HR'
                  AND title = :biz_title
                LIMIT 1
                """
            ),
            {"template_id": row["template_id"], "biz_title": BIZ_CARD_TITLE},
        ).scalar()

        conn.execute(
            sa.text(
                """
                UPDATE onboarding_template_tasks
                SET title = :id_title,
                    description = :id_desc,
                    updated_at = now()
                WHERE id = :id
                """
            ),
            {"id": row["id"], "id_title": ID_CARD_TITLE, "id_desc": ID_CARD_DESC},
        )

        if not has_biz:
            conn.execute(
                sa.text(
                    """
                    UPDATE onboarding_template_tasks
                    SET sort_order = sort_order + 1,
                        updated_at = now()
                    WHERE template_id = :template_id
                      AND sort_order > :sort_order
                    """
                ),
                {"template_id": row["template_id"], "sort_order": row["sort_order"]},
            )
            conn.execute(
                sa.text(
                    """
                    INSERT INTO onboarding_template_tasks (
                        id, tenant_id, template_id, title, description,
                        owner_type, owner_user_id, due_offset_days,
                        task_type, document_type, form_code,
                        sort_order, is_mandatory, created_at, updated_at
                    )
                    VALUES (
                        gen_random_uuid(), :tenant_id, :template_id, :biz_title, :biz_desc,
                        'HR'::onboarding_owner_type, :owner_user_id, :due_offset_days,
                        'GENERAL'::onboarding_task_type, NULL, NULL,
                        :sort_order, false, now(), now()
                    )
                    """
                ),
                {
                    "tenant_id": row["tenant_id"],
                    "template_id": row["template_id"],
                    "biz_title": BIZ_CARD_TITLE,
                    "biz_desc": BIZ_CARD_DESC,
                    "owner_user_id": row["owner_user_id"],
                    "due_offset_days": row["due_offset_days"],
                    "sort_order": row["sort_order"] + 1,
                },
            )


def downgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            """
            SELECT id, template_id, sort_order
            FROM onboarding_template_tasks
            WHERE title = :id_title AND owner_type::text = 'HR'
            """
        ),
        {"id_title": ID_CARD_TITLE},
    ).mappings().all()

    for row in rows:
        biz = conn.execute(
            sa.text(
                """
                SELECT id, sort_order
                FROM onboarding_template_tasks
                WHERE template_id = :template_id
                  AND owner_type::text = 'HR'
                  AND title = :biz_title
                LIMIT 1
                """
            ),
            {"template_id": row["template_id"], "biz_title": BIZ_CARD_TITLE},
        ).mappings().first()

        if biz:
            conn.execute(
                sa.text("DELETE FROM onboarding_template_tasks WHERE id = :id"),
                {"id": biz["id"]},
            )
            conn.execute(
                sa.text(
                    """
                    UPDATE onboarding_template_tasks
                    SET sort_order = sort_order - 1,
                        updated_at = now()
                    WHERE template_id = :template_id
                      AND sort_order > :sort_order
                    """
                ),
                {"template_id": row["template_id"], "sort_order": biz["sort_order"]},
            )

        conn.execute(
            sa.text(
                """
                UPDATE onboarding_template_tasks
                SET title = :old_title,
                    description = :old_desc,
                    updated_at = now()
                WHERE id = :id
                """
            ),
            {"id": row["id"], "old_title": OLD_TITLE, "old_desc": OLD_DESC},
        )
