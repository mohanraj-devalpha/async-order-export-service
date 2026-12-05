import asyncio
import logging
from datetime import timedelta

from arq import Retry

from app.config import settings
from app.services import jobs
from app.services.notifier import safe_notify
from app.services.query import build_orders_query
from app.services.tokens import download_url
from app.services.writers import make_writer

log = logging.getLogger("worker.tasks")

MAX_RETRIES = 3  # 1 initial attempt + 3 retries = max_tries 4
BATCH = 5000
JOB_TIMEOUT = 30 * 60
MAX_TRIES = MAX_RETRIES + 1


async def run_export(ctx: dict, job_id: str) -> None:
    """ARQ only re-runs a job on `Retry` (or worker death/timeout), so ordinary
    failures are converted to Retry with backoff until the final attempt."""
    try:
        await _run_export(ctx, job_id)
    except Exception as exc:
        sm = ctx["sessionmaker"]
        try_no = ctx.get("job_try", 1)
        reason = _short(exc)
        if try_no <= MAX_RETRIES:
            delay = 5 * 2 ** (try_no - 1)  # 5s, 10s, 20s
            log.warning(
                "export %s failed (try %s), retrying in %ss: %s", job_id, try_no, delay, reason
            )
            await jobs.mark_retrying(sm, job_id, error=f"attempt {try_no} failed: {reason}")
            raise Retry(defer=delay) from exc
        # ARQ logs the full traceback once when we re-raise below.
        log.error("export %s failed permanently after try %s: %s", job_id, try_no, reason)
        await jobs.mark_failed(sm, job_id, error=reason)
        job = await jobs.get_job(sm, job_id)
        email = await jobs.get_owner_email(sm, job_id)
        if job is not None and email:
            await safe_notify(
                ctx["notifier"],
                to=email,
                subject="Your export failed",
                body=f"Export {job_id} failed after {job.attempts} attempts: {reason}",
            )
        raise


def _short(exc: Exception) -> str:
    """First line of the error (SQLAlchemy appends the whole SQL statement)."""
    lines = str(exc).strip().splitlines()
    return (lines[0] if lines else exc.__class__.__name__)[:300]


async def _run_export(ctx: dict, job_id: str) -> None:
    sm = ctx["sessionmaker"]
    storage = ctx["storage"]

    job = await jobs.lock_and_mark_processing(sm, job_id)
    if job is None:  # already completed / expired / failed: idempotent no-op
        log.info("export %s: nothing to do", job_id)
        return

    fmt = job.format.value
    log.info("export %s: attempt %s, %s rows, %s", job_id, job.attempts, job.total_rows, fmt)
    # await asyncio.sleep(30)   # TEST ONLY: keep the job "processing" for 30s
    # raise RuntimeError("TEST: fake failure")   # TEST ONLY
    await asyncio.to_thread(storage.truncate, job_id, fmt)  # retry-safe: start from scratch

    stmt = build_orders_query(job.filters).execution_options(yield_per=BATCH)
    processed = 0
    async with sm() as s, s.begin():
        result = await s.stream(stmt)  # asyncpg server-side cursor
        with storage.open_tmp(job_id, fmt) as fh:
            writer = make_writer(fmt, fh)
            await asyncio.to_thread(writer.header)
            async for batch in result.partitions(BATCH):
                await asyncio.to_thread(writer.rows, batch)  # blocking I/O off the loop
                processed += len(batch)
                await jobs.update_progress(sm, job_id, processed)
            await asyncio.to_thread(writer.close)
    await asyncio.to_thread(storage.finalize, job_id, fmt)

    expires_at = jobs.now() + timedelta(hours=settings.DOWNLOAD_TTL_HOURS)
    await jobs.mark_completed(
        sm, job_id, file_path=storage.path(job_id, fmt), expires_at=expires_at
    )
    log.info("export %s: completed (%s rows)", job_id, processed)
    email = await jobs.get_owner_email(sm, job_id)
    if not email:
        return
    await safe_notify(
        ctx["notifier"],
        to=email,
        subject="Your export is ready",
        body=(
            f"Your export of {job.total_rows:,} orders is ready.\n"
            f"Download: {download_url(job_id, expires_at)}\n"
            f"This link expires at {expires_at:%Y-%m-%d %H:%M} UTC."
        ),
    )


async def purge_expired(ctx: dict) -> int:
    sm = ctx["sessionmaker"]
    paths = await jobs.expire_completed(sm)
    for path in paths:
        await asyncio.to_thread(ctx["storage"].delete, path)
    stale = await jobs.fail_stale(sm, older_than=timedelta(seconds=JOB_TIMEOUT * MAX_TRIES + 1800))
    if paths or stale:
        log.info("purge: expired %s file(s), failed %s stale job(s)", len(paths), stale)
    return len(paths)
