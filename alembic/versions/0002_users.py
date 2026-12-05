"""users table; export_jobs.user_id becomes a FK to users (normalised, no user_email copy)

Existing jobs are kept: one user is created per distinct (lowercased) job email, with an
unusable password ("!"), and each job is linked to it. Those users can't log in until a
password is set; new users come from POST /auth/register.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LIVE = sa.text("status NOT IN ('failed','expired')")


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("email", sa.Text, nullable=False),
        sa.Column("password_hash", sa.Text, nullable=False),
        sa.Column("full_name", sa.Text),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )

    # Backfill: one user per distinct email found on existing jobs.
    op.execute(
        "INSERT INTO users (id, email, password_hash) "
        "SELECT gen_random_uuid(), e, '!' FROM "
        "(SELECT DISTINCT lower(user_email) AS e FROM export_jobs) s"
    )
    op.add_column("export_jobs", sa.Column("owner_id", pg.UUID(as_uuid=True)))
    op.execute(
        "UPDATE export_jobs j SET owner_id = u.id FROM users u WHERE u.email = lower(j.user_email)"
    )

    op.drop_index("ux_jobs_idem", table_name="export_jobs")
    op.drop_index("ix_jobs_user_status", table_name="export_jobs")
    op.drop_column("export_jobs", "user_email")
    op.drop_column("export_jobs", "user_id")
    op.alter_column("export_jobs", "owner_id", new_column_name="user_id", nullable=False)
    op.create_foreign_key(
        "fk_export_jobs_user_id", "export_jobs", "users", ["user_id"], ["id"], ondelete="CASCADE"
    )
    op.create_index(
        "ux_jobs_idem",
        "export_jobs",
        ["user_id", "idempotency_key"],
        unique=True,
        postgresql_where=LIVE,
    )
    op.create_index("ix_jobs_user_status", "export_jobs", ["user_id", "status"])


def downgrade() -> None:
    op.add_column("export_jobs", sa.Column("user_id_text", sa.Text))
    op.add_column("export_jobs", sa.Column("user_email", sa.Text))
    op.execute(
        "UPDATE export_jobs j SET user_email = u.email, "
        "user_id_text = split_part(u.email, '@', 1) FROM users u WHERE u.id = j.user_id"
    )
    op.drop_index("ix_jobs_user_status", table_name="export_jobs")
    op.drop_index("ux_jobs_idem", table_name="export_jobs")
    op.drop_constraint("fk_export_jobs_user_id", "export_jobs", type_="foreignkey")
    op.drop_column("export_jobs", "user_id")
    op.alter_column("export_jobs", "user_id_text", new_column_name="user_id", nullable=False)
    op.alter_column("export_jobs", "user_email", nullable=False)
    op.create_index(
        "ux_jobs_idem",
        "export_jobs",
        ["user_id", "idempotency_key"],
        unique=True,
        postgresql_where=LIVE,
    )
    op.create_index("ix_jobs_user_status", "export_jobs", ["user_id", "status"])
    op.drop_table("users")
