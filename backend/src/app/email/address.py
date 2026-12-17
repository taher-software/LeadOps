"""Normalized email address, its check and its idempotency key.

The key is shared by the sender (provider `Idempotency-Key`) and the invitation (token nonce), so
that one address always gives the same request: a retry within the provider window is answered
without a second email.
"""

import hashlib

# Separators that never appear in a usable address (often several addresses in one cell).
# Whitespace of any kind is refused separately, with str.isspace.
FORBIDDEN_ADDRESS_CHARACTERS = frozenset(",;/")


def normalize_address(address: str) -> str:
    """Return the address trimmed and lower-cased."""
    return address.strip().lower()


def is_valid_address(address: str) -> bool:
    """Simple check of a normalized (trimmed, lower-cased) address.

    Valid when it has exactly one `@`, no whitespace of any kind, none of `,`, `;`, `/`, at least
    one character before the `@`, and a domain holding a `.` that neither starts nor ends with
    `.`. An empty address is invalid. This is not a full RFC 5322 check: it only keeps obviously
    malformed cells (or AI answers) from reaching the email provider.
    """
    if address.count("@") != 1:
        return False
    if any(c.isspace() or c in FORBIDDEN_ADDRESS_CHARACTERS for c in address):
        return False
    local, domain = address.split("@")
    return bool(local) and "." in domain and not domain.startswith(".") and not domain.endswith(".")


def idempotency_key(address: str) -> str:
    """Return the sha256 hex digest of the normalized address."""
    return hashlib.sha256(normalize_address(address).encode()).hexdigest()
