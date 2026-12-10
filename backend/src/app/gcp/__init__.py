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

    from app.gcp import get_async_cloud_tasks_client, get_cloud_tasks_client

    name = get_cloud_tasks_client().create_task(job, task_id=job.job_id)
    name = await get_async_cloud_tasks_client().create_task(job, task_id=job.job_id, delay=delay)

The getters also work as FastAPI dependencies, e.g.
`db: FirestoreClient = Depends(get_async_firestore_client)`, which tests can
replace through `app.dependency_overrides`. Call `<getter>.cache_clear()` to
drop the cached instance (e.g. between tests that each run their own event
loop, since an async client stays tied to the loop it first ran on).

`AlreadyExists` is the error of a create whose document id is taken; import it from here.

A lease (one holder at a time, until `expires_at`) is taken and released in one Firestore
transaction each; taking it is refused while it is held and not expired, even by the same holder
id unless `reentrant=True`; releasing deletes it only if `holder` still holds it:

    db = get_async_firestore_client()
    lease = {"holder": job_id, "expires_at": expires_at, ...}         # the lease document
    if await db.acquire_lease("leases", "prospection", lease, now=now):
        try:
            ...
        finally:
            await db.release_lease("leases", "prospection", holder=job_id)

The Pub/Sub getters read the project and topic from settings
(`GOOGLE_CLOUD_PROJECT`, `PUBSUB_JOBS_TOPIC`). At shutdown, call `.close()`
on any Pub/Sub client that was created, to flush queued messages.

The Cloud Tasks getters read the queue and target from the optional
`CLOUD_TASKS_*` settings and raise a `RuntimeError` naming any that is missing,
so the app starts without them until a job needs Cloud Tasks. Tasks are POSTed
to the `/cloud_task` worker route of `CLOUD_TASKS_SERVICE_URL` and signed as
`CLOUD_TASKS_SERVICE_ACCOUNT`, or, when unset, as the service account the app
runs as.

    from app.gcp import get_async_drive_client, get_drive_client

    file_id = get_drive_client().upload(pdf_bytes, "proposal.pdf", mime_type="application/pdf")
    content = await get_async_drive_client().download(file_id)
    ids = await get_async_drive_client().find_files("track.csv")   # same name, oldest first
    if await get_async_drive_client().can_edit(ids[0]):
        await get_async_drive_client().update(ids[0], csv_bytes, mime_type="text/csv")

The Drive getters act as one Google user (not a service account) through the
optional `DRIVE_CLIENT_ID`, `DRIVE_CLIENT_SECRET` and `DRIVE_REFRESH_TOKEN`
settings, and raise a `RuntimeError` naming any that is missing. Uploads and
searches by name use `DRIVE_FOLDER_ID` when set, otherwise the root of the
user's My Drive. `DriveFileError` (with its `status_code`) is the error of a
download, an update or `can_edit` answered 404 or 403, and of an upload
answered 403; a 403 rate limit is not one.
"""

from functools import lru_cache

from google.api_core.exceptions import AlreadyExists

from ..core.config import get_settings
from .cloud_tasks import CloudTasksClient
from .drive import DriveClient, DriveFileError
from .firestore import FirestoreClient
from .pub_sub import PubSubClient

__all__ = [
    "AlreadyExists",
    "CloudTasksClient",
    "DriveClient",
    "DriveFileError",
    "FirestoreClient",
    "PubSubClient",
    "get_async_cloud_tasks_client",
    "get_async_drive_client",
    "get_async_firestore_client",
    "get_async_pubsub_client",
    "get_cloud_tasks_client",
    "get_drive_client",
    "get_firestore_client",
    "get_pubsub_client",
]

# Path of the worker route that receives Cloud Tasks (routers/handler).
CLOUD_TASK_ROUTE = "/cloud_task"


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


def _jobs_cloud_tasks_client(is_async: bool) -> CloudTasksClient:
    settings = get_settings()
    required = {
        "CLOUD_TASKS_LOCATION": settings.cloud_tasks_location,
        "CLOUD_TASKS_QUEUE": settings.cloud_tasks_queue,
        "CLOUD_TASKS_SERVICE_URL": settings.cloud_tasks_service_url,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError(f"Cloud Tasks is not configured: set {', '.join(missing)}")

    service_url = str(settings.cloud_tasks_service_url).rstrip("/")
    return CloudTasksClient(
        project_id=settings.google_cloud_project,
        location=str(settings.cloud_tasks_location),
        queue=str(settings.cloud_tasks_queue),
        target_url=f"{service_url}{CLOUD_TASK_ROUTE}",
        service_account_email=settings.cloud_tasks_service_account,
        is_async=is_async,
        timeout=settings.cloud_tasks_timeout,
        audience=service_url,
    )


@lru_cache(maxsize=1)
def get_cloud_tasks_client() -> CloudTasksClient:
    """Return the shared blocking Cloud Tasks client for the jobs queue.

    Raises:
        RuntimeError: If a Cloud Tasks setting is missing (the message names it).
    """
    return _jobs_cloud_tasks_client(is_async=False)


@lru_cache(maxsize=1)
def get_async_cloud_tasks_client() -> CloudTasksClient:
    """Return the shared async Cloud Tasks client for the jobs queue.

    Raises:
        RuntimeError: If a Cloud Tasks setting is missing (the message names it).
    """
    return _jobs_cloud_tasks_client(is_async=True)


def _drive_client(is_async: bool) -> DriveClient:
    settings = get_settings()
    required = {
        "DRIVE_CLIENT_ID": settings.drive_client_id,
        "DRIVE_CLIENT_SECRET": settings.drive_client_secret,
        "DRIVE_REFRESH_TOKEN": settings.drive_refresh_token,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError(f"Google Drive is not configured: set {', '.join(missing)}")

    assert settings.drive_client_secret is not None and settings.drive_refresh_token is not None
    return DriveClient(
        client_id=str(settings.drive_client_id),
        client_secret=settings.drive_client_secret.get_secret_value(),
        refresh_token=settings.drive_refresh_token.get_secret_value(),
        default_folder_id=settings.drive_folder_id or None,
        is_async=is_async,
        timeout=settings.drive_timeout,
    )


@lru_cache(maxsize=1)
def get_drive_client() -> DriveClient:
    """Return the shared blocking Drive client.

    Raises:
        RuntimeError: If a Drive setting is missing (the message names it).
    """
    return _drive_client(is_async=False)


@lru_cache(maxsize=1)
def get_async_drive_client() -> DriveClient:
    """Return the shared async Drive client.

    Raises:
        RuntimeError: If a Drive setting is missing (the message names it).
    """
    return _drive_client(is_async=True)
