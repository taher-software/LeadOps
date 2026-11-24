"""
Google Cloud clients shared across the whole app.

Call these getters instead of constructing new clients: each one builds its
client on the first call and returns that same instance afterwards, so every
module reuses one connection. The underlying SDK client is itself created
lazily, so nothing connects to GCP until the first Firestore call.

    from app.gcp import get_async_firestore_client, get_firestore_client

    doc = get_firestore_client().get_document(...)               # plain `def` code
    doc = await get_async_firestore_client().get_document(...)   # `async def` code

The getters also work as FastAPI dependencies, e.g.
`db: FirestoreClient = Depends(get_async_firestore_client)`, which tests can
replace through `app.dependency_overrides`. Call `<getter>.cache_clear()` to
drop the cached instance (e.g. between tests that each run their own event
loop, since an async client stays tied to the loop it first ran on).
"""

from functools import lru_cache

from .firestore import FirestoreClient

__all__ = ["FirestoreClient", "get_async_firestore_client", "get_firestore_client"]


@lru_cache(maxsize=1)
def get_firestore_client() -> FirestoreClient:
    """Return the shared blocking Firestore client (scripts, sync endpoints, worker threads)."""
    return FirestoreClient()


@lru_cache(maxsize=1)
def get_async_firestore_client() -> FirestoreClient:
    """Return the shared async Firestore client (async endpoints and job handlers)."""
    return FirestoreClient(is_async=True)
