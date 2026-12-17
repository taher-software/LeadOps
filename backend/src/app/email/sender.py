"""`EmailSender`: the interface the app sends emails through, whatever the provider."""

from abc import ABC, abstractmethod


class EmailSender(ABC):
    """Sends one email.

    Implementations raise `EmailConfigError` when the sender is misconfigured,
    `EmailRefusedError` when the provider refuses this email, and let any other (transient)
    error propagate.
    """

    @abstractmethod
    async def send(self, *, to: str, subject: str, html: str, idempotency_key: str) -> str:
        """Send one HTML email to `to` and return the provider's message id.

        A second call with the same `idempotency_key` and the same email, within the provider's
        idempotency window, sends nothing and returns the first answer.
        """
