"""HMAC-signed download tokens: base64url("{job_id}.{exp}") + "." + base64url(sig)."""

import base64
import hashlib
import hmac
import time
from datetime import datetime

from app.config import settings


class InvalidToken(Exception):
    pass


class TokenExpired(InvalidToken):
    pass


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sig(payload: bytes) -> bytes:
    return hmac.new(settings.SECRET_KEY.encode(), payload, hashlib.sha256).digest()


def sign_download_token(job_id: str, exp: datetime | int) -> str:
    exp_ts = int(exp.timestamp()) if isinstance(exp, datetime) else int(exp)
    payload = f"{job_id}.{exp_ts}".encode()
    return f"{_b64e(payload)}.{_b64e(_sig(payload))}"


def verify_download_token(token: str) -> tuple[str, int]:
    """Return (job_id, exp). Raises InvalidToken on a bad signature,
    TokenExpired if the signature is valid but exp has passed."""
    try:
        p64, s64 = token.split(".", 1)
        payload, sig = _b64d(p64), _b64d(s64)
        job_id, exp_s = payload.decode().rsplit(".", 1)
        exp = int(exp_s)
    except (ValueError, UnicodeDecodeError) as exc:
        raise InvalidToken("malformed token") from exc
    if not hmac.compare_digest(sig, _sig(payload)):
        raise InvalidToken("bad signature")
    if exp < time.time():
        raise TokenExpired("token expired")
    return job_id, exp


def download_url(job_id: str, expires_at: datetime) -> str:
    token = sign_download_token(job_id, expires_at)
    return f"{settings.PUBLIC_BASE_URL.rstrip('/')}/exports/{job_id}/download?token={token}"
