"""Email sending, behind the `EmailSender` interface; Resend is the provider.

    from app.email import build_invitation, get_email_sender, idempotency_key, normalize_address

    address = normalize_address(raw)
    invitation = build_invitation(address)
    message_id = await get_email_sender().send(
        to=address, subject=invitation.subject, html=invitation.html,
        idempotency_key=idempotency_key(address),
    )

Errors: `EmailConfigError` (a `FunctionalJobError`: missing setting, wrong key or sender, never
retried), `EmailRefusedError` (this email is refused, the next ones can be sent); any other error
is transient and propagates (see `resend_sender` for the classification of Resend answers).

Settings, optional at startup and checked at build / send time: `RESEND_API_KEY`, `RESEND_FROM`,
`NEWSLETTER_BASE_URL`, `NEWSLETTER_SECRET_KEY`. `get_email_sender` is cached: call
`get_email_sender.cache_clear()` after the settings change (e.g. in tests).
"""

from functools import lru_cache

from ..core.config import get_settings
from .address import idempotency_key, normalize_address
from .errors import EmailConfigError, EmailRefusedError
from .invitation import CAMPAIGN, SUBJECT, Invitation, build_invitation
from .resend_sender import ResendEmailSender
from .sender import EmailSender

__all__ = [
    "CAMPAIGN",
    "SUBJECT",
    "EmailConfigError",
    "EmailRefusedError",
    "EmailSender",
    "Invitation",
    "ResendEmailSender",
    "build_invitation",
    "get_email_sender",
    "idempotency_key",
    "normalize_address",
]


@lru_cache(maxsize=1)
def get_email_sender() -> EmailSender:
    """Return the app's email sender, built once from the settings on first call."""
    settings = get_settings()
    return ResendEmailSender(api_key=settings.resend_api_key, sender=settings.resend_from)
