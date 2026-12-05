"""Job state transitions. Each call uses its own short transaction."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import ExportJob, JobStatus, User

SM = async_sessionmaker[AsyncSession]


def now() -> datetime:
    return datetime.now(UTC)


async def get_job(sm: SM, job_id: str) -> ExportJob | None:
    async with sm() as s:
        return await s.get(ExportJob, uuid.UUID(job_id))


async def get_owner_email(sm: SM, job_id: str) -> str | None:
    """The email lives only in users (normalised); join to find it."""
    async with sm() as s:
        return await s.scalar(
            select(User.email)
            .join(ExportJob, ExportJob.user_id == User.id)
            .where(ExportJob.id == uuid.UUID(job_id))
        )


async def lock_and_mark_processing(sm: SM, job_id: str) -> ExportJob | None:
    """Claim the job for this attempt. Returns None if there is nothing to do
    (unknown, or already completed / expired / failed) so re-runs are no-ops."""
    async with sm() as s, s.begin():
        job = (
            await s.execute(
                select(ExportJob).where(ExportJob.id == uuid.UUID(job_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if job is None or job.status in (
            JobStatus.completed,
            JobStatus.expired,
            JobStatus.failed,
        ):
            return None
        job.status = JobStatus.processing
        job.attempts += 1
        job.processed_rows = 0
        job.started_at = now()
        job.error = None
    return job


async def update_progress(sm: SM, job_id: str, processed: int) -> None:
    async with sm() as s, s.begin():
        await s.execute(
            update(ExportJob)
            .where(ExportJob.id == uuid.UUID(job_id))
            .values(processed_rows=processed)
        )


async def mark_completed(sm: SM, job_id: str, *, file_path: str, expires_at: datetime) -> None:
    async with sm() as s, s.begin():
        await s.execute(
            update(ExportJob)
            .where(ExportJob.id == uuid.UUID(job_id))
            .values(
                status=JobStatus.completed,
                processed_rows=ExportJob.total_rows,
                file_path=file_path,
                completed_at=now(),
                expires_at=expires_at,
                error=None,
            )
        )


async def mark_retrying(sm: SM, job_id: str, *, error: str) -> None:
    """Back to pending while waiting for the next attempt (still counts as running)."""
    async with sm() as s, s.begin():
        await s.execute(
            update(ExportJob)
            .where(ExportJob.id == uuid.UUID(job_id), ExportJob.status == JobStatus.processing)
            .values(status=JobStatus.pending, error=error)
        )


async def mark_failed(sm: SM, job_id: str, *, error: str) -> None:
    async with sm() as s, s.begin():
        await s.execute(
            update(ExportJob)
            .where(ExportJob.id == uuid.UUID(job_id))
            .values(status=JobStatus.failed, error=error[:2000])
        )


async def expire_completed(sm: SM) -> list[str]:
    """Mark completed jobs past expires_at as expired; return their file paths."""
    async with sm() as s, s.begin():
        rows = (
            await s.execute(
                text(
                    "UPDATE export_jobs SET status='expired' "
                    "WHERE status='completed' AND expires_at < now() RETURNING file_path"
                )
            )
        ).all()
    return [p for (p,) in rows if p]


async def fail_stale(sm: SM, older_than: timedelta) -> int:
    """Jobs stuck in processing (worker died after ARQ gave up) are failed so they
    stop counting against the user's concurrency limit."""
    async with sm() as s, s.begin():
        res = await s.execute(
            update(ExportJob)
            .where(
                ExportJob.status == JobStatus.processing,
                ExportJob.started_at < now() - older_than,
            )
            .values(status=JobStatus.failed, error="worker stopped responding")
        )
    return res.rowcount or 0
