import io

import openpyxl
from sqlalchemy import func, select

from app.models import ExportJob
from tests.conftest import headers

PAID_CSV = {"status": "paid", "format": "csv"}


async def _job_count(sessionmaker) -> int:
    async with sessionmaker() as s:
        return await s.scalar(select(func.count()).select_from(ExportJob))


async def test_exactly_threshold_streams_csv(client, seed_orders, fake_arq, sessionmaker):
    await seed_orders(10_000)
    r = await client.post("/exports", json=PAID_CSV, headers=headers())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert 'filename="orders.csv"' in r.headers["content-disposition"]
    lines = r.text.strip().splitlines()
    assert len(lines) == 10_001  # header + rows
    assert lines[0] == "id,customer,amount,status,created_at"
    assert fake_arq.enqueued == []
    assert await _job_count(sessionmaker) == 0


async def test_one_over_threshold_creates_job(client, seed_orders, fake_arq, sessionmaker):
    await seed_orders(10_001)
    r = await client.post("/exports", json=PAID_CSV, headers=headers())
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "pending"
    assert r.headers["location"] == f"/exports/{body['job_id']}"
    assert await _job_count(sessionmaker) == 1
    assert fake_arq.enqueued == [("run_export", (body["job_id"],), body["job_id"])]


async def test_small_xlsx_parses(client, seed_orders):
    await seed_orders(250)
    r = await client.post("/exports", json={"format": "xlsx"}, headers=headers())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    wb = openpyxl.load_workbook(io.BytesIO(r.content), read_only=True)
    rows = list(wb.active.iter_rows(values_only=True))
    assert rows[0] == ("id", "customer", "amount", "status", "created_at")
    assert len(rows) == 251


async def test_zero_rows_is_header_only(client, seed_orders):
    await seed_orders(50, status="shipped")
    r = await client.post("/exports", json=PAID_CSV, headers=headers())
    assert r.status_code == 200
    assert r.text.strip().splitlines() == ["id,customer,amount,status,created_at"]


async def test_filters_applied(client, seed_orders):
    await seed_orders(30, status="paid")
    await seed_orders(20, status="refunded")
    body = {
        "status": ["refunded"],
        "date_from": "2025-06-15",
        "date_to": "2025-06-15",
        "format": "csv",
    }
    r = await client.post("/exports", json=body, headers=headers())
    assert r.status_code == 200
    assert len(r.text.strip().splitlines()) == 21  # date-only date_to covers the whole day


async def test_validation(client):
    bad = [
        {"format": "pdf"},
        {"format": "csv", "status": "lost"},
        {"format": "csv", "date_from": "2025-02-01", "date_to": "2025-01-01"},
        {"format": "csv", "date_from": "yesterday"},
    ]
    for body in bad:
        r = await client.post("/exports", json=body, headers=headers())
        assert r.status_code == 422, body
    r = await client.post("/exports", json={"format": "csv"})  # no token
    assert r.status_code == 401
