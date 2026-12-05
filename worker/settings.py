import logging

from arq import cron
from arq.connections import RedisSettings
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.services.notifier import get_notifier
from app.services.storage import LocalStorage
from worker.tasks import JOB_TIMEOUT, MAX_TRIES, purge_expired, run_export

# ARQ logs its own lines; give only our loggers a handler so nothing is printed twice.
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
for _name in ("worker", "notifier"):
    _logger = logging.getLogger(_name)
    _logger.setLevel(logging.INFO)
    _logger.addHandler(_handler)
    _logger.propagate = False


async def startup(ctx: dict) -> None:
    ctx["engine"] = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
    ctx["sessionmaker"] = async_sessionmaker(ctx["engine"], expire_on_commit=False)
    ctx["storage"] = LocalStorage(settings.EXPORT_DIR)
    ctx["notifier"] = get_notifier()


async def shutdown(ctx: dict) -> None:
    await ctx["engine"].dispose()


class WorkerSettings:
    functions = [run_export]
    cron_jobs = [cron(purge_expired, minute=0)]  # hourly at :00
    redis_settings = RedisSettings.from_dsn(settings.REDIS_URL)
    on_startup = startup
    on_shutdown = shutdown
    max_tries = MAX_TRIES  # 1 initial + 3 retries
    job_timeout = JOB_TIMEOUT  # a 1M-row export must finish inside this
    max_jobs = 10  # concurrent jobs per worker process (per-user cap enforced by the API)
    keep_result = 3600
