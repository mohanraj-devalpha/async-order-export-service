import asyncio
import logging
import smtplib
from email.message import EmailMessage
from typing import Protocol

from app.config import settings

log = logging.getLogger("notifier")


class Notifier(Protocol):
    def send(self, *, to: str, subject: str, body: str) -> None: ...


class ConsoleEmailNotifier:
    def send(self, *, to: str, subject: str, body: str) -> None:
        bar = "=" * 64
        log.info(
            "\n%s\nEMAIL\nTo:      %s\nSubject: %s\n%s\n%s\n%s",
            bar,
            to,
            subject,
            "-" * 64,
            body,
            bar,
        )


class SmtpNotifier:
    def send(self, *, to: str, subject: str, body: str) -> None:
        msg = EmailMessage()
        msg["From"] = settings.SMTP_FROM
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=30) as smtp:
            if settings.SMTP_TLS:
                smtp.starttls()
            if settings.SMTP_USER:
                smtp.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
            smtp.send_message(msg)


def get_notifier() -> Notifier:
    if settings.NOTIFIER == "smtp":
        return SmtpNotifier()
    return ConsoleEmailNotifier()


async def safe_notify(notifier: Notifier, *, to: str, subject: str, body: str) -> None:
    """A mail failure is logged, never raised: it must not trigger a re-export."""
    try:
        await asyncio.to_thread(notifier.send, to=to, subject=subject, body=body)
    except Exception:
        log.exception("failed to send notification to %s (%s)", to, subject)
