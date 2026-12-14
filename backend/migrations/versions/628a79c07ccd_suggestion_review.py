"""suggestion review: notes, duplicates and the town a suggestion became

Revision ID: 628a79c07ccd
Revises: d8e2b4f6a1c3

Gives admins a proper review screen for suggestions and bug reports:

* suggestion_notes: timestamped internal notes, one row per note. Every
  existing non-empty suggestions.admin_notes is copied in as a first note
  (author unknown, dated when the suggestion was last updated). The old column
  is left in place and unchanged, so nothing stored is lost.
* suggestions.duplicate_of_id: set by an admin when one suggestion repeats
  another. Empty for every existing row.
* suggestions.city_id: the Bulletin town a town suggestion became. Empty for
  every existing row.

Downgrade keeps notes written after the upgrade: before the table is dropped,
each suggestion's notes (newest first, separated by blank lines) are written
back into admin_notes in full. admin_notes is a TEXT column, so nothing is
shortened however many notes a suggestion has; a downgrade loses only each
note's author and timestamp.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "628a79c07ccd"
down_revision: str | None = "d8e2b4f6a1c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

def upgrade() -> None:
    with op.batch_alter_table("suggestions") as batch:
        batch.add_column(sa.Column("duplicate_of_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("city_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_suggestions_duplicate_of",
            "suggestions",
            ["duplicate_of_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_foreign_key(
            "fk_suggestions_city", "cities", ["city_id"], ["id"], ondelete="SET NULL"
        )
        batch.create_index("ix_suggestions_duplicate_of_id", ["duplicate_of_id"])
        batch.create_index("ix_suggestions_city_id", ["city_id"])

    op.create_table(
        "suggestion_notes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("suggestion_id", sa.Integer(), nullable=False),
        sa.Column("author_id", sa.Integer(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["suggestion_id"], ["suggestions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["author_id"], ["users.id"], ondelete="SET NULL"),
    )
    op.create_index(
        "ix_suggestion_notes_suggestion_id", "suggestion_notes", ["suggestion_id"]
    )

    op.execute(
        """
        INSERT INTO suggestion_notes (suggestion_id, author_id, body, created_at)
        SELECT id, NULL, admin_notes, COALESCE(updated_at, created_at)
        FROM suggestions
        WHERE admin_notes IS NOT NULL AND TRIM(admin_notes) <> ''
        ORDER BY id
        """
    )


def downgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT suggestion_id, body FROM suggestion_notes "
            "ORDER BY suggestion_id, created_at DESC, id DESC"
        )
    ).fetchall()
    merged: dict[int, list[str]] = {}
    for suggestion_id, body in rows:
        merged.setdefault(suggestion_id, []).append(body)
    for suggestion_id, bodies in merged.items():
        conn.execute(
            sa.text("UPDATE suggestions SET admin_notes = :notes WHERE id = :id"),
            {"notes": "\n\n".join(bodies), "id": suggestion_id},
        )

    op.drop_index("ix_suggestion_notes_suggestion_id", table_name="suggestion_notes")
    op.drop_table("suggestion_notes")
    with op.batch_alter_table("suggestions") as batch:
        batch.drop_index("ix_suggestions_city_id")
        batch.drop_index("ix_suggestions_duplicate_of_id")
        batch.drop_constraint("fk_suggestions_city", type_="foreignkey")
        batch.drop_constraint("fk_suggestions_duplicate_of", type_="foreignkey")
        batch.drop_column("city_id")
        batch.drop_column("duplicate_of_id")
