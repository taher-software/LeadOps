"""`ResendEmailSender`: the `EmailSender` of Resend, the only module that imports its SDK.

The SDK is blocking: each send runs in a worker thread (`asyncio.to_thread`), with the SDK's
default HTTP client. The API key is given to the SDK at each send, from the settings.

Classification of the Resend errors (https://resend.com/docs/api-reference/errors):
    - `EmailConfigError`: 401, 403, and 400 or 422 whose error type is in `CONFIG_ERROR_TYPES`.
      A missing `RESEND_API_KEY` or `RESEND_FROM` too, raised before any request.
    - `EmailRefusedError`: any other 400, 404, 413 or 422 (this email is refused).
    - Anything else (429, 5xx, 409, timeout, connection error, unknown status) propagates
      unchanged: it is transient.

Logs and error messages carry the status and error type only, never the address, the body,
the idempotency key or the API key.
"""

import asyncio
import logging

import resend
from pydantic import SecretStr
from resend.exceptions import ResendError

from .errors import EmailConfigError, EmailRefusedError
from .sender import EmailSender

logger = logging.getLogger(__name__)

CONFIG_STATUSES = frozenset({401, 403})
# Error types that mean a wrong setup when answered 400 or 422, not a refused address.
CONFIG_ERROR_TYPES = frozenset(
    {
        "invalid_from_address",
        "missing_required_field",
        "missing_required_fields",
        "invalid_parameter",
        "invalid_access",
        "invalid_region",
        "invalid_idempotency_key",
    }
)
CONFIG_TYPE_STATUSES = frozenset({400, 422})
REFUSED_STATUSES = frozenset({400, 404, 413, 422})


def classify(error: ResendError) -> EmailConfigError | EmailRefusedError | None:
    """Return the app error matching a Resend error, or None when it is transient."""
    try:
        status = int(str(error.code))
    except ValueError:
        return None
    error_type = str(error.error_type)
    description = f"Resend answered {status} {error_type}"
    if status in CONFIG_STATUSES or (
        status in CONFIG_TYPE_STATUSES and error_type in CONFIG_ERROR_TYPES
    ):
        return EmailConfigError(f"{description}: check the Resend API key and sender settings")
    if status in REFUSED_STATUSES:
        return EmailRefusedError(f"{description}: the email was refused")
    return None


class ResendEmailSender(EmailSender):
    """Sends emails through Resend, from `sender`, with `api_key`.

    Both are optional here, so that the app starts without them; a send without one raises
    `EmailConfigError` naming the missing setting.
    """

    def __init__(self, *, api_key: SecretStr | None, sender: str | None) -> None:
        self._api_key = api_key
        self._sender = sender

    async def send(self, *, to: str, subject: str, html: str, idempotency_key: str) -> str:
        """Send one email through Resend and return its message id (see `EmailSender.send`)."""
        api_key = self._api_key.get_secret_value() if self._api_key is not None else ""
        if not api_key:
            raise EmailConfigError("The setting RESEND_API_KEY is missing")
        if not self._sender:
            raise EmailConfigError("The setting RESEND_FROM is missing")
        params: resend.Emails.SendParams = {
            "from": self._sender,
            "to": [to],
            "subject": subject,
            "html": html,
        }
        options: resend.Emails.SendOptions = {"idempotency_key": idempotency_key}
        try:
            return await asyncio.to_thread(_send, api_key, params, options)
        except ResendError as e:
            classified = classify(e)
            if classified is None:
                logger.warning(
                    "Resend send failed, transient",
                    extra={"status": str(e.code), "error_type": str(e.error_type)},
                )
                raise
            logger.warning(
                "Resend send failed",
                extra={
                    "status": str(e.code),
                    "error_type": str(e.error_type),
                    "outcome": type(classified).__name__,
                },
            )
            raise classified from None


def _send(api_key: str, params: resend.Emails.SendParams, options: resend.Emails.SendOptions) -> str:
    """Blocking SDK call, run in a worker thread."""
    resend.api_key = api_key
    response = resend.Emails.send(params, options)
    return str(response["id"])
