import asyncio

from sqlalchemy import func, select

from app.models import ExportJob, JobStatus
from tests.conftest import headers, uid

BODY = {"status": "paid", "format": "csv"}


async def _jobs(sessionmaker, user="u1") -> int:
    async with sessionmaker() as s:
        return await s.scalar(
            select(func.count()).select_from(ExportJob).where(ExportJob.user_id == uid(user))
        )


async def test_two_processing_blocks_third(client, seed_orders, make_job):
    await seed_orders(10_001)
    await make_job(status=JobStatus.processing)
    await make_job(status=JobStatus.processing)
    r = await client.post("/exports", json=BODY, headers=headers())
    assert r.status_code == 429
    assert r.json() == {"detail": "max 2 concurrent export jobs"}


async def test_pending_counts_as_running(client, seed_orders, make_job):
    await seed_orders(10_001)
    await make_job(status=JobStatus.pending)
    await make_job(status=JobStatus.processing)
    r = await client.post("/exports", json=BODY, headers=headers())
    assert r.status_code == 429


async def test_completed_frees_a_slot(client, seed_orders, make_job):
    await seed_orders(10_001)
    await make_job(status=JobStatus.completed)
    await make_job(status=JobStatus.processing)
    await make_job(status=JobStatus.failed)
    r = await client.post("/exports", json=BODY, headers=headers())
    assert r.status_code == 202


async def test_concurrent_distinct_posts_only_two_succeed(client, seed_orders, sessionmaker):
    await seed_orders(10_001)
    bodies = [{"format": "csv", "date_from": f"2020-01-0{i}"} for i in range(1, 6)]
    responses = await asyncio.gather(
        *[client.post("/exports", json=b, headers=headers()) for b in bodies]
    )
    codes = sorted(r.status_code for r in responses)
    assert codes == [202, 202, 429, 429, 429]
    assert await _jobs(sessionmaker) == 2


async def test_other_user_not_blocked(client, seed_orders, make_job):
    await seed_orders(10_001)
    await make_job("u1", status=JobStatus.processing)
    await make_job("u1", status=JobStatus.processing)
    r = await client.post("/exports", json=BODY, headers=headers("u2"))
    assert r.status_code == 202


async def test_small_export_not_blocked_by_running_jobs(client, seed_orders, make_job):
    """Small exports stream immediately and never occupy a job slot."""
    await seed_orders(100)
    await make_job(status=JobStatus.processing)
    await make_job(status=JobStatus.processing)
    r = await client.post("/exports", json=BODY, headers=headers())
    assert r.status_code == 200


async def test_duplicate_of_running_job_not_blocked(client, seed_orders):
    """Re-asking for one of your 2 running jobs returns it rather than 429."""
    await seed_orders(10_001)
    a = await client.post("/exports", json={"format": "csv"}, headers=headers())
    await client.post("/exports", json={"format": "xlsx"}, headers=headers())
    again = await client.post("/exports", json={"format": "csv"}, headers=headers())
    assert again.status_code == 202
    assert again.json()["job_id"] == a.json()["job_id"]
