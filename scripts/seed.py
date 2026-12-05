"""Seed the orders table with N deterministic rows via COPY.

Usage: python scripts/seed.py --rows 1000000 --batch 50000 --truncate --seed 42
"""

import argparse
import asyncio
import random
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import settings  # noqa: E402

STATUSES = ["paid", "shipped", "pending", "cancelled", "refunded"]
WEIGHTS = [55, 25, 10, 7, 3]
COLUMNS = ["customer", "amount", "status", "created_at"]
WINDOW = timedelta(days=730)  # ~24 months


def make_batch(rng: random.Random, n: int, now: datetime) -> list[tuple]:
    statuses = rng.choices(STATUSES, weights=WEIGHTS, k=n)
    window_s = WINDOW.total_seconds()
    return [
        (
            f"customer_{rng.randint(1, 50_000)}",
            Decimal(rng.uniform(5, 2000)).quantize(Decimal("0.01")),
            statuses[i],
            now - timedelta(seconds=rng.uniform(0, window_s)),
        )
        for i in range(n)
    ]


async def main(rows: int, batch: int, truncate: bool, seed: int) -> None:
    dsn = settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        if truncate:
            await conn.execute("TRUNCATE orders RESTART IDENTITY")
        rng = random.Random(seed)
        now = datetime.now(UTC)
        t0 = time.perf_counter()
        done = 0
        while done < rows:
            n = min(batch, rows - done)
            await conn.copy_records_to_table(
                "orders", records=make_batch(rng, n, now), columns=COLUMNS
            )
            done += n
            print(f"  inserted {done:,}/{rows:,}", flush=True)
        await conn.execute("ANALYZE orders")
        total = await conn.fetchval("SELECT count(*) FROM orders")
        print(f"done in {time.perf_counter() - t0:.1f}s — orders count = {total:,}")
    finally:
        await conn.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--rows", type=int, default=1_000_000)
    p.add_argument("--batch", type=int, default=50_000)
    p.add_argument("--truncate", action="store_true")
    p.add_argument("--seed", type=int, default=42)
    a = p.parse_args()
    asyncio.run(main(a.rows, a.batch, a.truncate, a.seed))
