"""public suggestions: bug page and expectation, town website, public reply,
per-address anonymous counter

Revision ID: e5c1a7b3d9f2
Revises: 628a79c07ccd

* suggestions.page_url and suggestions.expected: for bug reports, the Bulletin
  page or event it happened on (a path on this site) and what the person
  expected instead.
* suggestions.source_url: for town suggestions, the town's events website.
  Never fetched.
* suggestions.public_reply and public_reply_at: an optional answer the person
  sees beside the status of their suggestion.
* anonymous_address_days: per UTC day and hashed visitor address, the counter
  behind the per-address limit on messages from visitors who are not signed in.

All new columns are nullable and empty for every existing row, so nothing
stored changes on upgrade.

Downgrade keeps what people wrote in the new fields: before the columns are
dropped, a suggestion's page, expectation and events website are added to the
end of its details, and a public reply becomes an internal note (marked as the
reply that was shown), so no submission or reply is lost. The per-address
counter only holds today's hashed counts and is dropped.
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "e5c1a7b3d9f2"
down_revision: str | None = "628a79c07ccd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("suggestions") as batch:
        batch.add_column(sa.Column("page_url", sa.String(500), nullable=True))
        batch.add_column(sa.Column("expected", sa.Text(), nullable=True))
        batch.add_column(sa.Column("source_url", sa.String(500), nullable=True))
        batch.add_column(sa.Column("public_reply", sa.Text(), nullable=True))
        batch.add_column(
            sa.Column("public_reply_at", sa.DateTime(timezone=True), nullable=True)
        )
    op.create_table(
        "anonymous_address_days",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("address_hash", sa.String(64), primary_key=True),
        sa.Column("count", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, details, page_url, expected, source_url, public_reply, "
            "public_reply_at, updated_at, created_at FROM suggestions "
            "WHERE page_url IS NOT NULL OR expected IS NOT NULL "
            "OR source_url IS NOT NULL OR public_reply IS NOT NULL ORDER BY id"
        )
    ).fetchall()
    for row in rows:
        extra = [
            f"{label}: {value}"
            for label, value in (
                ("Page", row.page_url),
                ("Expected", row.expected),
                ("Events website", row.source_url),
            )
            if value
        ]
        if extra:
            details = "\n\n".join([row.details, *extra] if row.details else extra)
            conn.execute(
                sa.text("UPDATE suggestions SET details = :details WHERE id = :id"),
                {"details": details, "id": row.id},
            )
        if row.public_reply:
            conn.execute(
                sa.text(
                    "INSERT INTO suggestion_notes (suggestion_id, author_id, body, created_at) "
                    "VALUES (:id, NULL, :body, :at)"
                ),
                {
                    "id": row.id,
                    "body": f"Public response shown to the sender: {row.public_reply}",
                    "at": row.public_reply_at
                    or row.updated_at
                    or row.created_at
                    or datetime.now(UTC),
                },
            )

    op.drop_table("anonymous_address_days")
    with op.batch_alter_table("suggestions") as batch:
        batch.drop_column("public_reply_at")
        batch.drop_column("public_reply")
        batch.drop_column("source_url")
        batch.drop_column("expected")
        batch.drop_column("page_url")
