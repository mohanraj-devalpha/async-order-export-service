import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI

from app import db
from app.api.auth import router as auth_router
from app.api.exports import router as exports_router
from app.config import settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_engine()
    await asyncio.to_thread(Path(settings.EXPORT_DIR).mkdir, parents=True, exist_ok=True)
    app.state.arq = await create_pool(RedisSettings.from_dsn(settings.REDIS_URL))
    try:
        yield
    finally:
        await app.state.arq.aclose()
        await db.dispose_engine()


def create_app() -> FastAPI:
    app = FastAPI(title="Order Export Service", version="0.1.0", lifespan=lifespan)
    app.include_router(auth_router)
    app.include_router(exports_router)

    @app.get("/health", tags=["meta"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
