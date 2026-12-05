"""simplify users: id, username, email, password (hash), created_at, updated_at

- adds `username` (unique). Existing users get the part of their email before "@";
  if two users would get the same name, the later ones get a _2, _3, … suffix.
- adds `updated_at`
- renames `password_hash` -> `password` (it still holds the argon2 hash, never plain text)
- drops `full_name` and `is_active`

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("username", sa.Text))
    op.execute(
        """
        UPDATE users u SET username = n.name
        FROM (
            SELECT id,
                   lower(split_part(email, '@', 1))
                   || CASE WHEN rn > 1 THEN '_' || rn ELSE '' END AS name
            FROM (
                SELECT id, email,
                       row_number() OVER (
                           PARTITION BY lower(split_part(email, '@', 1)) ORDER BY created_at, id
                       ) AS rn
                FROM users
            ) ranked
        ) n
        WHERE n.id = u.id
        """
    )
    op.alter_column("users", "username", nullable=False)
    op.create_unique_constraint("uq_users_username", "users", ["username"])

    op.add_column(
        "users",
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.alter_column("users", "password_hash", new_column_name="password")
    op.drop_column("users", "full_name")
    op.drop_column("users", "is_active")


def downgrade() -> None:
    op.add_column(
        "users", sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true())
    )
    op.add_column("users", sa.Column("full_name", sa.Text))
    op.alter_column("users", "password", new_column_name="password_hash")
    op.drop_column("users", "updated_at")
    op.drop_constraint("uq_users_username", "users", type_="unique")
    op.drop_column("users", "username")
