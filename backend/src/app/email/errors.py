"""Errors of an email send, as the job handlers see them.

- `EmailConfigError`: the sender is not configured correctly (a missing setting, a rejected API
  key, a sender address or parameter refused by the provider). No email can be sent until it is
  fixed, so it is a `FunctionalJobError`: never retried.
- `EmailRefusedError`: the provider refused this one email (e.g. an address it rejects). The next
  email may succeed; a retry of this one would not.
- Any other error (rate limit, provider outage, timeout, connection error) is transient: it is
  left to propagate, so that the handler retries.

Messages name the setting or the provider status and error type, never an address, a token,
a body or a secret.
"""

from ..globals.error import FunctionalJobError


class EmailConfigError(FunctionalJobError):
    """The email sender is misconfigured; no email can be sent until it is fixed."""


class EmailRefusedError(Exception):
    """The provider refused this email; the other emails can still be sent."""
