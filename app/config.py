from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    DATABASE_URL: str = "postgresql+asyncpg://app:app@localhost:5432/exports"
    REDIS_URL: str = "redis://localhost:6379/0"
    EXPORT_DIR: str = "/data/exports"
    SECRET_KEY: str = "change-me"  # signs download links
    PUBLIC_BASE_URL: str = "http://localhost:8000"

    # Access token: short-lived, sent on every API call.
    JWT_SECRET: str = "dev-only-jwt-secret-change-me-in-production-0001"
    JWT_EXPIRE_MINUTES: int = 15
    # Refresh token: long-lived, only used at POST /auth/refresh. Separate secret on purpose.
    JWT_REFRESH_SECRET: str = "dev-only-refresh-secret-change-me-in-production-01"
    REFRESH_EXPIRE_DAYS: int = 7
    JWT_ALGORITHM: str = "HS256"

    SYNC_EXPORT_MAX_ROWS: int = 10_000
    MAX_ACTIVE_JOBS_PER_USER: int = 2
    DOWNLOAD_TTL_HOURS: int = 24

    NOTIFIER: str = "console"  # console | smtp
    SMTP_HOST: str = "mailpit"
    SMTP_PORT: int = 1025
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = "exports@example.com"
    SMTP_TLS: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
