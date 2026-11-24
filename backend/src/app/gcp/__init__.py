"""
Google Cloud clients shared across the whole app.

Call these getters instead of constructing new clients: each one builds its
client on the first call and returns that same instance afterwards, so every
module reuses one connection. The underlying SDK clients are themselves
created lazily, so nothing connects to GCP until the first real call.

    from app.gcp import get_async_firestore_client, get_firestore_client

    doc = get_firestore_client().get_document(...)               # plain `def` code
    doc = await get_async_firestore_client().get_document(...)   # `async def` code

    from app.gcp import get_async_pubsub_client, get_pubsub_client

    message_id = get_pubsub_client().publish(job, **job.attributes)
    message_id = await get_async_pubsub_client().publish(job, **job.attributes)

The getters also work as FastAPI dependencies, e.g.
`db: FirestoreClient = Depends(get_async_firestore_client)`, which tests can
replace through `app.dependency_overrides`. Call `<getter>.cache_clear()` to
drop the cached instance (e.g. between tests that each run their own event
loop, since an async client stays tied to the loop it first ran on).

The Pub/Sub getters read the project and topic from settings
(`GOOGLE_CLOUD_PROJECT`, `PUBSUB_JOBS_TOPIC`). At shutdown, call `.close()`
on any Pub/Sub client that was created, to flush queued messages.
"""

from functools import lru_cache

from ..core.config import get_settings
from .firestore import FirestoreClient
from .pub_sub import PubSubClient

__all__ = [
    "FirestoreClient",
    "PubSubClient",
    "get_async_firestore_client",
    "get_async_pubsub_client",
    "get_firestore_client",
    "get_pubsub_client",
]


@lru_cache(maxsize=1)
def get_firestore_client() -> FirestoreClient:
    """Return the shared blocking Firestore client (scripts, sync endpoints, worker threads)."""
    return FirestoreClient()


@lru_cache(maxsize=1)
def get_async_firestore_client() -> FirestoreClient:
    """Return the shared async Firestore client (async endpoints and job handlers)."""
    return FirestoreClient(is_async=True)


def _jobs_pubsub_client(is_async: bool) -> PubSubClient:
    settings = get_settings()
    return PubSubClient(
        project_id=settings.google_cloud_project,
        topic=settings.pubsub_jobs_topic,
        is_async=is_async,
        timeout=settings.pubsub_publish_timeout,
    )


@lru_cache(maxsize=1)
def get_pubsub_client() -> PubSubClient:
    """Return the shared blocking publisher for the jobs topic."""
    return _jobs_pubsub_client(is_async=False)


@lru_cache(maxsize=1)
def get_async_pubsub_client() -> PubSubClient:
    """Return the shared async publisher for the jobs topic."""
    return _jobs_pubsub_client(is_async=True)
