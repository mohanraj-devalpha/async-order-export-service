"""initial: orders + export_jobs

Revision ID: 0001
Revises:
Create Date: 2026-12-04
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

order_status = pg.ENUM(
    "pending", "paid", "shipped", "cancelled", "refunded", name="order_status", create_type=False
)
export_format = pg.ENUM("csv", "xlsx", name="export_format", create_type=False)
job_status = pg.ENUM(
    "pending", "processing", "completed", "failed", "expired", name="job_status", create_type=False
)


def upgrade() -> None:
    bind = op.get_bind()
    order_status.create(bind, checkfirst=True)
    export_format.create(bind, checkfirst=True)
    job_status.create(bind, checkfirst=True)

    op.create_table(
        "orders",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("customer", sa.Text, nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("status", order_status, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_orders_status_created", "orders", ["status", "created_at"])
    op.create_index("ix_orders_created", "orders", ["created_at"])

    op.create_table(
        "export_jobs",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", sa.Text, nullable=False),
        sa.Column("user_email", sa.Text, nullable=False),
        sa.Column("idempotency_key", sa.Text, nullable=False),
        sa.Column("filters", pg.JSONB, nullable=False),
        sa.Column("format", export_format, nullable=False),
        sa.Column("status", job_status, nullable=False, server_default="pending"),
        sa.Column("total_rows", sa.Integer, nullable=False),
        sa.Column("processed_rows", sa.Integer, nullable=False, server_default="0"),
        sa.Column("attempts", sa.SmallInteger, nullable=False, server_default="0"),
        sa.Column("error", sa.Text),
        sa.Column("file_path", sa.Text),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
    )
    # Idempotency: one live job per (user, request). Hand-written partial index.
    op.create_index(
        "ux_jobs_idem",
        "export_jobs",
        ["user_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("status NOT IN ('failed','expired')"),
    )
    op.create_index("ix_jobs_user_status", "export_jobs", ["user_id", "status"])
    op.create_index(
        "ix_jobs_expires",
        "export_jobs",
        ["expires_at"],
        postgresql_where=sa.text("status = 'completed'"),
    )


def downgrade() -> None:
    op.drop_index("ix_jobs_expires", table_name="export_jobs")
    op.drop_index("ix_jobs_user_status", table_name="export_jobs")
    op.drop_index("ux_jobs_idem", table_name="export_jobs")
    op.drop_table("export_jobs")
    op.drop_index("ix_orders_created", table_name="orders")
    op.drop_index("ix_orders_status_created", table_name="orders")
    op.drop_table("orders")

    bind = op.get_bind()
    job_status.drop(bind, checkfirst=True)
    export_format.drop(bind, checkfirst=True)
    order_status.drop(bind, checkfirst=True)
