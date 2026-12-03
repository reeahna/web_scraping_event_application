"""test account flag on users and suggestions

Revision ID: d4b8e2f6a1c3
Revises: c1e5a9d3f7b2

Adds users.is_test_account (set only by the server when the person proves
they hold the TEST_USER_EMAIL inbox) and suggestions.is_test (copied from the
account when a suggestion or bug report is sent, so it stays classified even
if the account is later deleted). Both default to false, so every existing
row stays an ordinary account or submission.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4b8e2f6a1c3"
down_revision: str | None = "c1e5a9d3f7b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(
            sa.Column(
                "is_test_account", sa.Boolean(), nullable=False, server_default=sa.false()
            )
        )
    with op.batch_alter_table("suggestions") as batch:
        batch.add_column(
            sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch.create_index("ix_suggestions_is_test", ["is_test"])


def downgrade() -> None:
    with op.batch_alter_table("suggestions") as batch:
        batch.drop_index("ix_suggestions_is_test")
        batch.drop_column("is_test")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("is_test_account")
