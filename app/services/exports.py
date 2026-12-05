"""POST /exports decision logic: idempotency, per-user concurrency, size decision.

All three rules run in one transaction serialised per user by a Postgres
advisory lock, so concurrent requests from the same user cannot race."""

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import ACTIVE_STATUSES, ExportJob, JobStatus, User
from app.schemas import ExportRequest
from app.services.query import build_count_query


class TooManyJobs(Exception):
    pass


@dataclass
class Decision:
    """Either stream (job is None) or hand off to a background job."""

    filters: dict[str, Any]
    format: str
    total_rows: int
    job: ExportJob | None = None
    created: bool = False


def idempotency_key(user_id: uuid.UUID | str, filters: dict[str, Any], fmt: str) -> str:
    canonical = json.dumps(filters, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{user_id}|{canonical}|{fmt}".encode()).hexdigest()


async def _find_live(session: AsyncSession, user_id: uuid.UUID, key: str) -> ExportJob | None:
    return (
        await session.execute(
            select(ExportJob).where(
                ExportJob.user_id == user_id,
                ExportJob.idempotency_key == key,
                ExportJob.status.not_in([JobStatus.failed, JobStatus.expired]),
            )
        )
    ).scalar_one_or_none()


async def create_or_get_job(session: AsyncSession, user: User, req: ExportRequest) -> Decision:
    filters = req.normalised_filters()
    fmt = req.format.value
    key = idempotency_key(user.id, filters, fmt)

    async with session.begin():
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:u))"), {"u": str(user.id)}
        )

        # RULE: idempotency — same user + same request -> same job
        existing = await _find_live(session, user.id, key)
        if existing is not None:
            return Decision(filters, fmt, existing.total_rows, job=existing)

        # RULE: max N running (pending + processing) jobs per user
        active = await session.scalar(
            select(func.count())
            .select_from(ExportJob)
            .where(ExportJob.user_id == user.id, ExportJob.status.in_(ACTIVE_STATUSES))
        )
        # size decision (exact, index-backed)
        n = await session.scalar(build_count_query(filters))
        if n <= settings.SYNC_EXPORT_MAX_ROWS:
            return Decision(filters, fmt, n)

        if active >= settings.MAX_ACTIVE_JOBS_PER_USER:
            raise TooManyJobs

        job = ExportJob(
            id=uuid.uuid4(),
            user_id=user.id,
            idempotency_key=key,
            filters=filters,
            format=fmt,
            status=JobStatus.pending,
            total_rows=n,
            processed_rows=0,
            attempts=0,
        )
        try:
            async with session.begin_nested():
                session.add(job)
        except IntegrityError:
            # ux_jobs_idem: a concurrent request won (only possible if the lock was bypassed)
            existing = await _find_live(session, user.id, key)
            return Decision(filters, fmt, n, job=existing)

    return Decision(filters, fmt, n, job=job, created=True)
