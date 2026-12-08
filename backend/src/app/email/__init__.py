"""Email sending, behind the `EmailSender` interface; Resend is the provider.

    from app.email import build_invitation, get_email_sender, idempotency_key, normalize_address

    address = normalize_address(raw)
    invitation = build_invitation(address)
    message_id = await get_email_sender().send(
        to=address, subject=invitation.subject, html=invitation.html,
        idempotency_key=idempotency_key(address),
    )

    await send_admin_alert(file_id=file_id, reason=AlertReason.TRACK_FILE_CONFLICT, job_id=job_id)

`send_admin_alert` emails `ADMIN_EMAIL` (optional) when a leads file is stopped as failed; it never
raises (see `alert`).

Errors: `EmailConfigError` (a `FunctionalJobError`: missing setting, wrong key or sender, never
retried), `EmailRefusedError` (this email is refused, the next ones can be sent); any other error
is transient and propagates (see `resend_sender` for the classification of Resend answers).

Settings, optional at startup and checked at build / send time: `RESEND_API_KEY`, `RESEND_FROM`,
`NEWSLETTER_BASE_URL`, `NEWSLETTER_SECRET_KEY`, `ADMIN_EMAIL`. `get_email_sender` is cached: call
`get_email_sender.cache_clear()` after the settings change (e.g. in tests).
"""

from functools import lru_cache

from ..core.config import get_settings
from .address import idempotency_key, normalize_address
from .alert import Alert, AlertReason, alert_idempotency_key, build_alert, send_admin_alert
from .errors import EmailConfigError, EmailRefusedError
from .invitation import CAMPAIGN, SUBJECT, Invitation, build_invitation
from .resend_sender import ResendEmailSender
from .sender import EmailSender

__all__ = [
    "CAMPAIGN",
    "Alert",
    "AlertReason",
    "SUBJECT",
    "EmailConfigError",
    "EmailRefusedError",
    "EmailSender",
    "Invitation",
    "ResendEmailSender",
    "alert_idempotency_key",
    "build_alert",
    "build_invitation",
    "get_email_sender",
    "idempotency_key",
    "normalize_address",
    "send_admin_alert",
]


@lru_cache(maxsize=1)
def get_email_sender() -> EmailSender:
    """Return the app's email sender, built once from the settings on first call."""
    settings = get_settings()
    return ResendEmailSender(api_key=settings.resend_api_key, sender=settings.resend_from)
