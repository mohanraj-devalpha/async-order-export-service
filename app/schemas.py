import uuid
from datetime import UTC, date, datetime, time
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.models import ExportFormat, OrderStatus


def _parse_bound(value: str, *, end_of_day: bool) -> datetime:
    """ISO date or datetime -> aware UTC datetime. Naive datetimes are taken as UTC.

    A date-only upper bound covers the whole day (inclusive)."""
    if len(value) == 10:  # YYYY-MM-DD
        d = date.fromisoformat(value)
        return datetime.combine(d, time.max if end_of_day else time.min, tzinfo=UTC)
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date_from: str | None = None
    date_to: str | None = None
    status: OrderStatus | list[OrderStatus] | None = None
    format: ExportFormat

    @field_validator("date_from", "date_to")
    @classmethod
    def _check_iso(cls, v: str | None) -> str | None:
        if v is None:
            return v
        try:
            _parse_bound(v, end_of_day=False)
        except ValueError as exc:
            raise ValueError("must be an ISO date or datetime") from exc
        return v

    @model_validator(mode="after")
    def _check_range(self) -> "ExportRequest":
        if isinstance(self.status, list) and not self.status:
            raise ValueError("status list must not be empty")
        f = self.normalised_filters()
        if f["date_from"] and f["date_to"]:
            if datetime.fromisoformat(f["date_from"]) > datetime.fromisoformat(f["date_to"]):
                raise ValueError("date_from must be <= date_to")
        return self

    def normalised_filters(self) -> dict[str, Any]:
        """Canonical, JSON-safe filters: status sorted+deduped, dates as ISO UTC."""
        status = self.status
        if status is not None:
            items = status if isinstance(status, list) else [status]
            status = sorted({s.value for s in items})
        return {
            "date_from": (
                _parse_bound(self.date_from, end_of_day=False).isoformat()
                if self.date_from
                else None
            ),
            "date_to": (
                _parse_bound(self.date_to, end_of_day=True).isoformat() if self.date_to else None
            ),
            "status": status,
        }


class JobCreated(BaseModel):
    job_id: str
    status: str


class JobStatusOut(BaseModel):
    job_id: str
    status: str
    progress: int
    total_rows: int
    attempts: int
    error: str | None
    download_url: str | None
    expires_at: datetime | None


# ---------------------------------------------------------------- auth
class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=3, max_length=50, pattern=r"^[A-Za-z0-9_.-]+$")
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(description="Your username or your email")
    password: str


class RefreshIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    username: str
    email: str
    created_at: datetime
    updated_at: datetime


class RefreshTokenOut(BaseModel):
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int  # seconds


class AccessTokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int  # seconds
