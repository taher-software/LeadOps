"""
Cloud Tasks wrapper usable in synchronous or asynchronous mode.

    sync_queue = CloudTasksClient("my-project", "europe-west1", "jobs",
                                  target_url="https://api.example.run.app/cloud_task")
    async_queue = CloudTasksClient(..., is_async=True)

    name = sync_queue.create_task(job, task_id=job.job_id)
    name = await async_queue.create_task(job, task_id=job.job_id, delay=timedelta(minutes=10))

Each task is an HTTP POST of the JSON body to `target_url`, signed with an OIDC
token, so the receiving service can require authentication. The token is
issued for `service_account_email` when given; otherwise for the service
account the app runs as, read from Application Default Credentials on the
first task (Cloud Run, App Engine, Compute Engine, GKE, a key file or an
impersonated account all work). Google only signs these tokens for service
accounts: a local user login must impersonate one
(`gcloud auth application-default login --impersonate-service-account=<sa>`)
or set the email explicitly. Use Cloud Tasks rather than Pub/Sub when a job needs a
delay or a schedule time, rate limiting, or per-task retry control.

Duplicate protection: with a `task_id`, the task gets a deterministic name
(a hash of the id). Cloud Tasks refuses a second task with the same name, and
this client treats that refusal as "already enqueued" and returns the existing
name, so retrying the same publish never creates two tasks. A name stays
reserved for about an hour after its task finished or was deleted.

This class only creates tasks. Queues are infrastructure: create them outside
the app (console, gcloud or IaC), with their retry policy and max attempts, so
the identity creating tasks only needs `roles/cloudtasks.enqueuer` and
`roles/iam.serviceAccountUser` on the signing service account, which itself
needs permission to invoke the target (e.g. `roles/run.invoker`).
"""

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import Any

import google.auth
import google.auth.transport.requests
from google.api_core import exceptions
from google.cloud import tasks_v2
from pydantic import BaseModel

logger = logging.getLogger(__name__)

# A method's return value: the result itself in sync mode, an awaitable of it in async mode.
type Result[T] = T | Awaitable[T]

# What `create_task` accepts as the request body.
type TaskData = bytes | str | dict[str, Any] | BaseModel


def _encode(data: TaskData) -> bytes:
    """Serialize a task body to bytes: models and dicts as JSON, str as UTF-8."""
    if isinstance(data, bytes):
        return data
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, BaseModel):
        return data.model_dump_json().encode("utf-8")
    if isinstance(data, dict):
        return json.dumps(data).encode("utf-8")
    raise ValueError("data must be bytes, str, dict or a pydantic model")


def _task_name_suffix(task_id: str) -> str:
    """Deterministic task name for an id.

    Hashed because Cloud Tasks serves sequential or prefix-sharing names more slowly,
    and because job ids may contain characters a task name does not allow.
    """
    return hashlib.sha256(task_id.encode("utf-8")).hexdigest()


def _schedule_time(schedule_time: datetime | None, delay: timedelta | None) -> datetime | None:
    """Resolve the dispatch time from either an absolute time or a delay from now."""
    if schedule_time is not None and delay is not None:
        raise ValueError("pass schedule_time or delay, not both")
    if delay is not None:
        if delay < timedelta(0):
            raise ValueError("delay must not be negative")
        return datetime.now(UTC) + delay
    if schedule_time is not None and schedule_time.tzinfo is None:
        raise ValueError("schedule_time must be timezone-aware (use UTC)")
    return schedule_time


def _runtime_service_account_email() -> str:
    """Email of the service account behind Application Default Credentials.

    Raises:
        RuntimeError: If the credentials are not a service account (e.g. a user
            login that does not impersonate one).
    """
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    email = getattr(credentials, "service_account_email", None)
    if email == "default":
        # Metadata-server credentials (Cloud Run, App Engine, Compute Engine, GKE)
        # only learn their real email on the first refresh.
        credentials.refresh(google.auth.transport.requests.Request())
        email = credentials.service_account_email
    if not email or "@" not in email:
        raise RuntimeError(
            "Cannot sign Cloud Tasks requests: the current credentials are not a service account. "
            "Set CLOUD_TASKS_SERVICE_ACCOUNT, or log in with "
            "`gcloud auth application-default login --impersonate-service-account=<sa>`."
        )
    return email


class CloudTasksClient:
    """
    Thin wrapper around the Cloud Tasks SDK for one queue and one HTTP target.

    With `is_async=False` (the default), `create_task` blocks until Cloud Tasks
    accepts the task and returns its full name: use it from plain `def` code.
    With `is_async=True`, `create_task` returns an awaitable of the name: use it
    from `async def` code. Both modes apply the same validation and raise the
    same errors.

    The underlying SDK client (`tasks_v2.CloudTasksClient` or
    `tasks_v2.CloudTasksAsyncClient`) is created lazily on first use and can be
    injected, so importing or instantiating this class never opens a GCP
    connection and tests can pass a fake client.

    The signing service account is `service_account_email`, or, when omitted,
    the one behind Application Default Credentials, resolved once on the first
    task and reused.

    Errors are logged and re-raised unchanged: `exceptions.NotFound` if the
    queue doesn't exist, `exceptions.PermissionDenied`, `Unauthenticated`, any
    other `google.api_core` error. `exceptions.AlreadyExists` on a named task is
    not an error: the task is already enqueued. Invalid arguments raise
    `ValueError`.
    """

    def __init__(
        self,
        project_id: str,
        location: str,
        queue: str,
        target_url: str,
        service_account_email: str | None = None,
        is_async: bool = False,
        client: tasks_v2.CloudTasksClient | tasks_v2.CloudTasksAsyncClient | None = None,
        timeout: float = 30.0,
        audience: str | None = None,
    ):
        """
        Args:
            project_id: GCP project that owns the queue
            location: Queue region, e.g. `europe-west1`
            queue: Queue ID (not the full path); the queue must already exist
            target_url: Full URL each task is POSTed to (the worker route)
            service_account_email: Service account whose OIDC token signs each
                request. Omit to use the service account the app runs as.
            is_async: False (default) for a blocking `create_task`, True for one
                that must be awaited
            client: An already-constructed SDK client matching `is_async` (or a
                test double). If omitted, one is created on first use with
                Application Default Credentials.
            timeout: Seconds to wait for Cloud Tasks to accept each task
            audience: OIDC audience; defaults to `target_url`'s origin, which
                is what Cloud Run expects
        """
        for name, value in (("project_id", project_id), ("location", location), ("queue", queue)):
            if not value or not isinstance(value, str):
                raise ValueError(f"{name} must be a non-empty string")
        if service_account_email is not None and (not service_account_email or "@" not in service_account_email):
            raise ValueError("service_account_email must be a service account email")
        if not isinstance(target_url, str) or not target_url.startswith("https://"):
            raise ValueError("target_url must be an https:// URL")
        if timeout <= 0:
            raise ValueError("timeout must be positive")

        self._is_async = is_async
        self._client = client
        self._timeout = timeout
        self._target_url = target_url
        self._service_account_email = service_account_email
        self._audience = audience or "/".join(target_url.split("/", 3)[:3])
        self._queue_path = tasks_v2.CloudTasksClient.queue_path(project_id, location, queue)

    @property
    def is_async(self) -> bool:
        """True if `create_task` returns an awaitable, False if it returns the task name directly."""
        return self._is_async

    @property
    def queue_path(self) -> str:
        """Full queue path, `projects/{project}/locations/{location}/queues/{queue}`."""
        return self._queue_path

    @property
    def client(self) -> tasks_v2.CloudTasksClient | tasks_v2.CloudTasksAsyncClient:
        """The underlying SDK client, created on first use."""
        if self._client is None:
            mode = "async" if self._is_async else "sync"
            logger.info("Initializing Cloud Tasks client (%s)", mode)
            self._client = tasks_v2.CloudTasksAsyncClient() if self._is_async else tasks_v2.CloudTasksClient()
        return self._client

    def create_task(
        self,
        data: TaskData,
        *,
        task_id: str | None = None,
        schedule_time: datetime | None = None,
        delay: timedelta | None = None,
    ) -> Result[str]:
        """
        Enqueue one HTTP task that POSTs `data` as JSON to the target URL.

        Args:
            data: Request body. `bytes` are sent as is, `str` as UTF-8, and
                dicts and pydantic models as JSON.
            task_id: Deduplication key (for a job, its `job_id`). Two calls with
                the same id create one task. Omit it to let Cloud Tasks name the
                task, with no duplicate protection.
            schedule_time: When to dispatch the task (timezone-aware). Omit for now.
            delay: Dispatch after this delay from now. Exclusive with `schedule_time`.

        Returns:
            str: The full task name (an awaitable of it in async mode).

        Raises:
            ValueError: If an argument is invalid
            RuntimeError: If no service account is given and the current
                credentials are not one
            exceptions.NotFound: If the queue doesn't exist
            exceptions.GoogleAPICallError: Any other Cloud Tasks error
        """
        if task_id is not None and (not task_id or not isinstance(task_id, str)):
            raise ValueError("task_id must be a non-empty string")
        body = _encode(data)
        dispatch_at = _schedule_time(schedule_time, delay)

        if self._is_async:
            return self._create_async(body, task_id, dispatch_at)
        return self._create_sync(body, task_id, dispatch_at)

    def _build_task(
        self, body: bytes, task_id: str | None, dispatch_at: datetime | None, service_account_email: str
    ) -> tasks_v2.Task:
        task = tasks_v2.Task(
            http_request=tasks_v2.HttpRequest(
                http_method=tasks_v2.HttpMethod.POST,
                url=self._target_url,
                headers={"Content-Type": "application/json"},
                body=body,
                oidc_token=tasks_v2.OidcToken(
                    service_account_email=service_account_email,
                    audience=self._audience,
                ),
            ),
        )
        if task_id is not None:
            task.name = f"{self._queue_path}/tasks/{_task_name_suffix(task_id)}"
        if dispatch_at is not None:
            task.schedule_time = dispatch_at
        return task

    def _signing_email(self) -> str:
        """The signing service account, resolved from the credentials once if not given."""
        if self._service_account_email is None:
            self._service_account_email = _runtime_service_account_email()
            logger.info("Cloud Tasks requests signed as %s", self._service_account_email)
        return self._service_account_email

    def _create_sync(self, body: bytes, task_id: str | None, dispatch_at: datetime | None) -> str:
        task = self._build_task(body, task_id, dispatch_at, self._signing_email())
        try:
            created = self.client.create_task(parent=self._queue_path, task=task, timeout=self._timeout)
        except exceptions.AlreadyExists:
            return self._already_enqueued(task)
        except Exception as e:
            self._log_failure(e, task)
            raise
        self._log_success(created.name, task)
        return created.name

    async def _create_async(self, body: bytes, task_id: str | None, dispatch_at: datetime | None) -> str:
        # Resolving the default account may call the metadata server: keep it off the event loop.
        email = self._service_account_email or await asyncio.to_thread(self._signing_email)
        task = self._build_task(body, task_id, dispatch_at, email)
        try:
            created = await self.client.create_task(parent=self._queue_path, task=task, timeout=self._timeout)
        except exceptions.AlreadyExists:
            return self._already_enqueued(task)
        except Exception as e:
            self._log_failure(e, task)
            raise
        self._log_success(created.name, task)
        return created.name

    def _already_enqueued(self, task: tasks_v2.Task) -> str:
        logger.info("Task %s already enqueued, not created again", task.name)
        return task.name

    def _log_success(self, name: str, task: tasks_v2.Task) -> None:
        # The body is caller data: only the task name and dispatch time are logged.
        scheduled = task.schedule_time.isoformat() if "schedule_time" in task else "now"
        logger.info("Created task %s (dispatch: %s)", name, scheduled)

    def _log_failure(self, error: Exception, task: tasks_v2.Task) -> None:
        if isinstance(error, exceptions.NotFound):
            message = "Queue %s not found when creating task %s: %s"
        elif isinstance(error, exceptions.PermissionDenied):
            message = (
                "Permission denied creating a task in %s (task %s). Check the "
                "roles/cloudtasks.enqueuer and roles/iam.serviceAccountUser grants: %s"
            )
        elif isinstance(error, exceptions.Unauthenticated):
            message = "Authentication failed creating a task in %s (task %s): %s"
        elif isinstance(error, exceptions.DeadlineExceeded):
            message = "Timeout creating a task in %s (task %s): %s"
        else:
            message = "Unexpected error creating a task in %s (task %s): %s"

        logger.error(message, self._queue_path, task.name or "unnamed", error, exc_info=True)
