import enum
import uuid
from datetime import datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class OrderStatus(enum.StrEnum):
    pending = "pending"
    paid = "paid"
    shipped = "shipped"
    cancelled = "cancelled"
    refunded = "refunded"


class ExportFormat(enum.StrEnum):
    csv = "csv"
    xlsx = "xlsx"


class JobStatus(enum.StrEnum):
    pending = "pending"
    processing = "processing"
    completed = "completed"
    failed = "failed"
    expired = "expired"  # internal; shown to clients as failed


def _values(e: type[enum.Enum]) -> list[str]:
    return [m.value for m in e]


# Types are created by the Alembic migration (or explicitly by the test fixture).
order_status_enum = pg.ENUM(
    OrderStatus, name="order_status", values_callable=_values, create_type=False
)
export_format_enum = pg.ENUM(
    ExportFormat, name="export_format", values_callable=_values, create_type=False
)
job_status_enum = pg.ENUM(JobStatus, name="job_status", values_callable=_values, create_type=False)
ALL_ENUMS = (order_status_enum, export_format_enum, job_status_enum)

ACTIVE_STATUSES = (JobStatus.pending, JobStatus.processing)
LIVE_IDEM_WHERE = sa.text("status NOT IN ('failed','expired')")


class User(Base):
    """Single source of truth for user identity; jobs only reference users.id."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), primary_key=True)
    username: Mapped[str] = mapped_column(sa.Text, nullable=False)  # stored lowercase
    email: Mapped[str] = mapped_column(sa.Text, nullable=False)  # stored lowercase
    password: Mapped[str] = mapped_column(sa.Text, nullable=False)  # argon2 hash, never plain
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
    )

    __table_args__ = (
        sa.UniqueConstraint("username", name="uq_users_username"),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=True)
    customer: Mapped[str] = mapped_column(sa.Text, nullable=False)
    amount: Mapped[Decimal] = mapped_column(sa.Numeric(12, 2), nullable=False)
    status: Mapped[OrderStatus] = mapped_column(order_status_enum, nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)

    __table_args__ = (
        sa.Index("ix_orders_status_created", "status", "created_at"),
        sa.Index("ix_orders_created", "created_at"),
    )


class ExportJob(Base):
    __tablename__ = "export_jobs"

    id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        pg.UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE", name="fk_export_jobs_user_id"),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    filters: Mapped[dict] = mapped_column(pg.JSONB, nullable=False)
    format: Mapped[ExportFormat] = mapped_column(export_format_enum, nullable=False)
    status: Mapped[JobStatus] = mapped_column(
        job_status_enum, nullable=False, server_default=JobStatus.pending.value
    )
    total_rows: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    processed_rows: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="0")
    attempts: Mapped[int] = mapped_column(sa.SmallInteger, nullable=False, server_default="0")
    error: Mapped[str | None] = mapped_column(sa.Text)
    file_path: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.Index(
            "ux_jobs_idem",
            "user_id",
            "idempotency_key",
            unique=True,
            postgresql_where=LIVE_IDEM_WHERE,
        ),
        sa.Index("ix_jobs_user_status", "user_id", "status"),
        sa.Index(
            "ix_jobs_expires",
            "expires_at",
            postgresql_where=sa.text("status = 'completed'"),
        ),
    )
