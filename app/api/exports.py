import asyncio
import csv
import io
import logging
import os
import tempfile
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from app import db
from app.api.deps import current_user, get_arq, optional_user
from app.models import ExportJob, JobStatus, User
from app.schemas import ExportRequest, JobCreated, JobStatusOut
from app.services.exports import TooManyJobs, create_or_get_job
from app.services.query import HEADERS, build_orders_query
from app.services.tokens import InvalidToken, TokenExpired, download_url, verify_download_token
from app.services.writers import CSV_MIME, MIME, XLSX_MIME, XlsxWriter, csv_row

log = logging.getLogger(__name__)
router = APIRouter(prefix="/exports", tags=["exports"])

BATCH = 5000
EXPIRED_MSG = "download link expired"


# ---------------------------------------------------------------- small path
async def _iter_csv(filters: dict[str, Any]) -> AsyncIterator[bytes]:
    """Row-by-row CSV. Owns its session: the request one is gone before streaming ends."""
    async with db.SessionLocal() as s, s.begin():
        result = await s.stream(build_orders_query(filters).execution_options(yield_per=BATCH))
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(HEADERS)
        async for row in result:
            w.writerow(csv_row(row))
            if buf.tell() > 64 * 1024:
                yield buf.getvalue().encode()
                buf.seek(0)
                buf.truncate()
        yield buf.getvalue().encode()


async def _build_xlsx(filters: dict[str, Any]) -> str:
    """xlsx is a zip: build it on disk (write-only mode), then stream the file."""
    fd, path = tempfile.mkstemp(suffix=".xlsx")
    try:
        with os.fdopen(fd, "wb") as fh:
            writer = XlsxWriter(fh)
            writer.header()
            async with db.SessionLocal() as s, s.begin():
                result = await s.stream(
                    build_orders_query(filters).execution_options(yield_per=BATCH)
                )
                async for part in result.partitions(BATCH):
                    await asyncio.to_thread(writer.rows, part)
            await asyncio.to_thread(writer.close)
    except BaseException:
        os.remove(path)
        raise
    return path


def _attachment(name: str) -> dict[str, str]:
    return {"Content-Disposition": f'attachment; filename="{name}"'}


# ---------------------------------------------------------------- endpoints
@router.post(
    "",
    status_code=202,
    response_model=JobCreated,
    responses={200: {"description": "≤ threshold rows: file streamed"}, 429: {}},
)
async def create_export(
    body: ExportRequest,
    user: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(db.get_session)],
    arq=Depends(get_arq),
):
    try:
        decision = await create_or_get_job(session, user, body)
    except TooManyJobs:
        return JSONResponse(status_code=429, content={"detail": "max 2 concurrent export jobs"})

    if decision.job is None:  # small: stream in the response
        if decision.format == "csv":
            return StreamingResponse(
                _iter_csv(decision.filters),
                media_type=CSV_MIME,
                headers=_attachment("orders.csv"),
            )
        path = await _build_xlsx(decision.filters)
        return FileResponse(
            path,
            media_type=XLSX_MIME,
            filename="orders.xlsx",
            background=BackgroundTask(os.remove, path),
        )

    job = decision.job
    job_id = str(job.id)
    if job.status == JobStatus.pending:
        # After commit. Also re-sent for an existing pending job, in case the first
        # enqueue was lost; ARQ ignores a _job_id that is already queued.
        await arq.enqueue_job("run_export", job_id, _job_id=job_id)
    status = _public_status(job)[0]
    return JSONResponse(
        status_code=202,
        content={"job_id": job_id, "status": status},
        headers={"Location": f"/exports/{job_id}"},
    )


def _is_expired(job: ExportJob) -> bool:
    if job.status == JobStatus.expired:
        return True
    return (
        job.status == JobStatus.completed
        and job.expires_at is not None
        and job.expires_at <= datetime.now(UTC)
    )


def _public_status(job: ExportJob) -> tuple[str, str | None]:
    if _is_expired(job):
        return JobStatus.failed.value, EXPIRED_MSG
    return job.status.value, job.error


def _progress(job: ExportJob, status: str) -> int:
    if status == "completed":
        return 100
    if job.status == JobStatus.pending and job.attempts == 0:
        return 0
    if job.total_rows <= 0:
        return 0
    return min(100, job.processed_rows * 100 // job.total_rows)


async def _load_job(session: AsyncSession, job_id: str) -> ExportJob | None:
    try:
        jid = uuid.UUID(job_id)
    except ValueError:
        return None
    return await session.get(ExportJob, jid)


@router.get("/{job_id}", response_model=JobStatusOut)
async def get_export(
    job_id: str,
    user: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(db.get_session)],
):
    job = await _load_job(session, job_id)
    if job is None or job.user_id != user.id:
        raise HTTPException(status_code=404, detail="job not found")
    status, error = _public_status(job)
    ready = status == "completed"
    return JobStatusOut(
        job_id=str(job.id),
        status=status,
        progress=_progress(job, status),
        total_rows=job.total_rows,
        attempts=job.attempts,
        error=error,
        download_url=download_url(str(job.id), job.expires_at) if ready else None,
        expires_at=job.expires_at if ready else None,
    )


@router.get("/{job_id}/download", responses={409: {}, 410: {}})
async def download_export(
    job_id: str,
    session: Annotated[AsyncSession, Depends(db.get_session)],
    user: Annotated[User | None, Depends(optional_user)],
    token: str | None = None,
) -> Response:
    job = await _load_job(session, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")

    allowed = user is not None and job.user_id == user.id
    if not allowed and token:
        try:
            tok_job, _ = verify_download_token(token)
            allowed = tok_job == str(job.id)
        except TokenExpired:
            raise HTTPException(status_code=410, detail=EXPIRED_MSG) from None
        except InvalidToken:
            allowed = False
    if not allowed:
        raise HTTPException(status_code=404, detail="job not found")

    if _is_expired(job):
        raise HTTPException(status_code=410, detail=EXPIRED_MSG)
    if job.status != JobStatus.completed or not job.file_path:
        raise HTTPException(status_code=409, detail=f"job is {job.status.value}")
    if not await asyncio.to_thread(os.path.exists, job.file_path):
        raise HTTPException(status_code=410, detail="file no longer available")

    fmt = job.format.value
    return FileResponse(job.file_path, media_type=MIME[fmt], filename=f"orders-{job.id}.{fmt}")
