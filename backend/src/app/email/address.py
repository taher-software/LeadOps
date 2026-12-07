"""Normalized email address and its idempotency key.

The key is shared by the sender (provider `Idempotency-Key`) and the invitation (token nonce), so
that one address always gives the same request: a retry within the provider window is answered
without a second email.
"""

import hashlib


def normalize_address(address: str) -> str:
    """Return the address trimmed and lower-cased."""
    return address.strip().lower()


def idempotency_key(address: str) -> str:
    """Return the sha256 hex digest of the normalized address."""
    return hashlib.sha256(normalize_address(address).encode()).hexdigest()
