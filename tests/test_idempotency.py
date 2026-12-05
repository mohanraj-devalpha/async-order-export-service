import asyncio

from sqlalchemy import func, select, update

from app.models import ExportJob, JobStatus
from app.schemas import ExportRequest
from app.services.exports import idempotency_key
from tests.conftest import headers

BODY = {"status": "paid", "date_from": "2025-01-01", "format": "csv"}


async def _jobs(sessionmaker) -> int:
    async with sessionmaker() as s:
        return await s.scalar(select(func.count()).select_from(ExportJob))


async def test_same_request_twice_returns_same_job(client, seed_orders, fake_arq, sessionmaker):
    await seed_orders(10_001)
    r1 = await client.post("/exports", json=BODY, headers=headers())
    r2 = await client.post("/exports", json=BODY, headers=headers())
    assert r1.status_code == r2.status_code == 202
    assert r1.json()["job_id"] == r2.json()["job_id"]
    assert await _jobs(sessionmaker) == 1
    assert len(fake_arq.enqueued) == 1


def test_equivalent_bodies_share_a_key():
    variants = [
        {"status": "paid", "date_from": "2025-01-01", "format": "csv"},
        {"format": "csv", "date_from": "2025-01-01", "status": "paid"},  # key order
        {"status": ["paid"], "date_from": "2025-01-01", "format": "csv"},  # str vs list
        {"status": ["paid"], "date_from": "2025-01-01T00:00:00Z", "format": "csv"},  # date/dt
    ]
    keys = {idempotency_key("u1", ExportRequest(**v).normalised_filters(), "csv") for v in variants}
    assert len(keys) == 1

    multi_a = ExportRequest(status=["shipped", "paid"], format="csv").normalised_filters()
    multi_b = ExportRequest(status=["paid", "shipped", "paid"], format="csv").normalised_filters()
    assert idempotency_key("u1", multi_a, "csv") == idempotency_key("u1", multi_b, "csv")
    # different user or format -> different key
    assert idempotency_key("u1", multi_a, "csv") != idempotency_key("u2", multi_a, "csv")
    assert idempotency_key("u1", multi_a, "csv") != idempotency_key("u1", multi_a, "xlsx")


async def test_reordered_body_over_http_hits_same_job(client, seed_orders, sessionmaker):
    await seed_orders(10_001)
    r1 = await client.post("/exports", json=BODY, headers=headers())
    r2 = await client.post(
        "/exports",
        json={"format": "csv", "status": ["paid"], "date_from": "2025-01-01"},
        headers=headers(),
    )
    assert r1.json()["job_id"] == r2.json()["job_id"]
    assert await _jobs(sessionmaker) == 1


async def test_concurrent_identical_posts_create_one_job(
    client, seed_orders, fake_arq, sessionmaker
):
    await seed_orders(10_001)
    responses = await asyncio.gather(
        *[client.post("/exports", json=BODY, headers=headers()) for _ in range(10)]
    )
    assert {r.status_code for r in responses} == {202}
    assert len({r.json()["job_id"] for r in responses}) == 1
    assert await _jobs(sessionmaker) == 1
    assert len(fake_arq.enqueued) == 1


async def test_failed_job_allows_new_job(client, seed_orders, sessionmaker):
    await seed_orders(10_001)
    first = (await client.post("/exports", json=BODY, headers=headers())).json()["job_id"]
    async with sessionmaker() as s, s.begin():
        await s.execute(update(ExportJob).values(status=JobStatus.failed))
    second = (await client.post("/exports", json=BODY, headers=headers())).json()["job_id"]
    assert first != second
    assert await _jobs(sessionmaker) == 2


async def test_completed_job_is_returned_until_expired(client, seed_orders, sessionmaker):
    await seed_orders(10_001)
    first = (await client.post("/exports", json=BODY, headers=headers())).json()["job_id"]
    async with sessionmaker() as s, s.begin():
        await s.execute(update(ExportJob).values(status=JobStatus.completed))
    r = await client.post("/exports", json=BODY, headers=headers())
    assert r.json() == {"job_id": first, "status": "completed"}
    async with sessionmaker() as s, s.begin():
        await s.execute(update(ExportJob).values(status=JobStatus.expired))
    assert (await client.post("/exports", json=BODY, headers=headers())).json()["job_id"] != first


async def test_same_body_different_users_are_separate(client, seed_orders, sessionmaker):
    await seed_orders(10_001)
    a = (await client.post("/exports", json=BODY, headers=headers("alice"))).json()["job_id"]
    b = (await client.post("/exports", json=BODY, headers=headers("bob"))).json()["job_id"]
    assert a != b
