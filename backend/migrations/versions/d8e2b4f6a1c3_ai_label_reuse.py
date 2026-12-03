"""ai label reuse

Revision ID: d8e2b4f6a1c3
Revises: c3a7e1f9b2d5

Category reuse for AI labeling (app.services.ai_label_reuse), off unless
AI_LABEL_REUSE_MODE says otherwise:

* events.ai_content_digest: digest of the words the model read, stored with
  ai_input_hash from now on. Existing rows stay NULL (no data is computed
  here); scripts/ai_label_reuse.py backfill fills them when asked to.
* events.ai_label_origin: NULL for a label the model gave, else how the
  category was reused.
* ix_events_reuse_key on (city_id, website_id, ai_content_digest).
* ai_label_reuses: one row per reuse decision (shadow or applied), with the
  previous state an applied one replaced.
* ai_reuse_checks: waiting events the reuse sweep has already looked at.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8e2b4f6a1c3"
down_revision: str | None = "c3a7e1f9b2d5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("events") as batch:
        batch.add_column(sa.Column("ai_content_digest", sa.String(length=64)))
        batch.add_column(sa.Column("ai_label_origin", sa.String(length=16)))
    op.create_index(
        "ix_events_reuse_key", "events", ["city_id", "website_id", "ai_content_digest"]
    )
    op.create_table(
        "ai_label_reuses",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column(
            "event_id", sa.Integer(),
            sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("city_id", sa.Integer(), nullable=False),
        sa.Column("website_id", sa.Integer(), nullable=False),
        sa.Column("content_digest", sa.String(length=64), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=False),
        sa.Column("support_count", sa.Integer(), nullable=False),
        sa.Column("source_event_ids", sa.JSON(), nullable=False),
        sa.Column("prev_category_id", sa.Integer()),
        sa.Column("prev_category_source", sa.String(length=32)),
        sa.Column("prev_ai_prompt_version", sa.String(length=16)),
        sa.Column("prev_ai_label_status", sa.String(length=16)),
        sa.Column("prev_ai_model", sa.String(length=100)),
        sa.Column("model_outcome_category_id", sa.Integer()),
        sa.Column("model_outcome_at", sa.DateTime(timezone=True)),
        sa.Column("validated_at", sa.DateTime(timezone=True)),
        sa.Column("staled_at", sa.DateTime(timezone=True)),
        sa.Column("reverted_at", sa.DateTime(timezone=True)),
        sa.Column("closed_reason", sa.String(length=200)),
    )
    op.create_index("ix_ai_label_reuses_created_at", "ai_label_reuses", ["created_at"])
    op.create_index("ix_ai_label_reuses_event_id", "ai_label_reuses", ["event_id"])
    op.create_index("ix_ai_label_reuses_validated_at", "ai_label_reuses", ["validated_at"])
    op.create_table(
        "ai_reuse_checks",
        sa.Column(
            "event_id", sa.Integer(),
            sa.ForeignKey("events.id", ondelete="CASCADE"), primary_key=True,
        ),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("city_id", sa.Integer(), nullable=True),
        sa.Column("website_id", sa.Integer(), nullable=True),
        sa.Column("content_digest", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_ai_reuse_checks_key", "ai_reuse_checks", ["city_id", "website_id", "content_digest"]
    )


def downgrade() -> None:
    op.drop_index("ix_ai_reuse_checks_key", table_name="ai_reuse_checks")
    op.drop_table("ai_reuse_checks")
    op.drop_index("ix_ai_label_reuses_validated_at", table_name="ai_label_reuses")
    op.drop_index("ix_ai_label_reuses_event_id", table_name="ai_label_reuses")
    op.drop_index("ix_ai_label_reuses_created_at", table_name="ai_label_reuses")
    op.drop_table("ai_label_reuses")
    op.drop_index("ix_events_reuse_key", table_name="events")
    with op.batch_alter_table("events") as batch:
        batch.drop_column("ai_label_origin")
        batch.drop_column("ai_content_digest")
