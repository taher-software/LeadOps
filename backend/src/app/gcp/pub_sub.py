"""
Pub/Sub publisher wrapper usable in synchronous or asynchronous mode.

    sync_bus = PubSubClient("my-project", "my-topic")
    async_bus = PubSubClient("my-project", "my-topic", is_async=True)

    message_id = sync_bus.publish(b"...", source="api")
    message_id = await async_bus.publish(b"...", source="api")

The SDK's `publish()` never blocks: it queues the message for a background
batching thread and returns a `concurrent.futures.Future`. Sync mode waits on
that future with a timeout; async mode awaits it through
`asyncio.wrap_future`, so the event loop stays free while Pub/Sub confirms.

This class only publishes. Topics and subscriptions are infrastructure:
create them outside the app (console, gcloud or IaC), so the runtime
service account only needs `roles/pubsub.publisher`.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable
from concurrent.futures import Future
from typing import Any

from google.api_core import exceptions
from google.cloud import pubsub_v1
from pydantic import BaseModel

logger = logging.getLogger(__name__)

# A method's return value: the result itself in sync mode, an awaitable of it in async mode.
type Result[T] = T | Awaitable[T]

# What `publish` accepts as the message body.
type MessageData = bytes | str | dict[str, Any] | BaseModel


def _encode(data: MessageData) -> bytes:
    """Serialize a message body to bytes: models and dicts as JSON, str as UTF-8."""
    if isinstance(data, bytes):
        return data
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, BaseModel):
        return data.model_dump_json().encode("utf-8")
    if isinstance(data, dict):
        return json.dumps(data).encode("utf-8")
    raise ValueError("data must be bytes, str, dict or a pydantic model")


def _validate_attributes(attributes: dict[str, Any]) -> None:
    """Pub/Sub attributes must be string keys mapped to string values."""
    for key, value in attributes.items():
        if not isinstance(value, str):
            raise ValueError(f"attribute '{key}' must be a str, got {type(value).__name__}")


class PubSubClient:
    """
    Thin wrapper around `google.cloud.pubsub_v1.PublisherClient` for one topic.

    With `is_async=False` (the default), `publish` blocks until Pub/Sub
    confirms the message and returns its message ID: use it from plain `def`
    code. With `is_async=True`, `publish` returns an awaitable of the message
    ID: use it from `async def` code. Both modes apply the same validation
    and raise the same errors.

    The underlying `PublisherClient` is created lazily (only on first publish)
    and can be injected, so importing or instantiating this class never opens
    a GCP connection and tests can pass a fake publisher.

    Errors are logged and re-raised unchanged: `exceptions.NotFound` if the
    topic doesn't exist, `exceptions.PermissionDenied`, `Unauthenticated`, any
    other `google.api_core` error, or `TimeoutError` if Pub/Sub doesn't
    confirm within `timeout`. Invalid arguments raise `ValueError`.
    """

    def __init__(
        self,
        project_id: str,
        topic: str,
        is_async: bool = False,
        publisher: pubsub_v1.PublisherClient | None = None,
        timeout: float = 30.0,
    ):
        """
        Args:
            project_id: GCP project that owns the topic
            topic: Topic ID (not the full path); the topic must already exist
            is_async: False (default) for a blocking `publish`, True for one
                that must be awaited
            publisher: An already-constructed `PublisherClient` (or a test
                double). If omitted, one is created on first publish using
                Application Default Credentials.
            timeout: Seconds to wait for Pub/Sub to confirm each publish
        """
        if not project_id or not isinstance(project_id, str):
            raise ValueError("project_id must be a non-empty string")
        if not topic or not isinstance(topic, str):
            raise ValueError("topic must be a non-empty string")
        if timeout <= 0:
            raise ValueError("timeout must be positive")

        self._is_async = is_async
        self._publisher = publisher
        self._timeout = timeout
        self._topic_path = pubsub_v1.PublisherClient.topic_path(project_id, topic)

    @property
    def is_async(self) -> bool:
        """True if `publish` returns an awaitable, False if it returns the message ID directly."""
        return self._is_async

    @property
    def topic_path(self) -> str:
        """Full topic path, `projects/{project_id}/topics/{topic}`."""
        return self._topic_path

    @property
    def publisher(self) -> pubsub_v1.PublisherClient:
        """The underlying `PublisherClient`, created on first use."""
        if self._publisher is None:
            logger.info("Initializing Pub/Sub publisher client")
            self._publisher = pubsub_v1.PublisherClient()
        return self._publisher

    def publish(self, data: MessageData, **attributes: str) -> Result[str]:
        """
        Publish one message to the topic.

        Args:
            data: Message body. `bytes` are sent as is, `str` as UTF-8, and
                dicts and pydantic models as JSON.
            **attributes: Optional message attributes (string values only),
                e.g. to let subscriptions filter on a message type.

        Returns:
            str: The message ID Pub/Sub assigned (an awaitable of it in async mode).

        Raises:
            ValueError: If data or an attribute has an unsupported type
            exceptions.NotFound: If the topic doesn't exist
            TimeoutError: If Pub/Sub doesn't confirm within the timeout
        """
        body = _encode(data)
        _validate_attributes(attributes)

        # Queues the message and returns immediately; errors surface on the future.
        future = self.publisher.publish(self._topic_path, body, **attributes)

        if self._is_async:
            return self._await_confirmation(future, attributes)
        return self._wait_for_confirmation(future, attributes)

    def _wait_for_confirmation(self, future: Future, attributes: dict[str, str]) -> str:
        try:
            message_id = future.result(timeout=self._timeout)
        except Exception as e:
            self._log_failure(e, attributes)
            raise
        self._log_success(message_id, attributes)
        return message_id

    async def _await_confirmation(self, future: Future, attributes: dict[str, str]) -> str:
        try:
            message_id = await asyncio.wait_for(asyncio.wrap_future(future), self._timeout)
        except Exception as e:
            self._log_failure(e, attributes)
            raise
        self._log_success(message_id, attributes)
        return message_id

    def _log_success(self, message_id: str, attributes: dict[str, str]) -> None:
        # Attribute values are caller data, so only their keys are logged.
        logger.info(
            "Published message %s to %s (attributes: %s)",
            message_id,
            self._topic_path,
            sorted(attributes),
        )

    def _log_failure(self, error: Exception, attributes: dict[str, str]) -> None:
        if isinstance(error, exceptions.NotFound):
            message = "Topic %s not found when publishing (attributes: %s): %s"
        elif isinstance(error, exceptions.PermissionDenied):
            message = (
                "Permission denied publishing to %s (attributes: %s). "
                "Check the roles/pubsub.publisher grant: %s"
            )
        elif isinstance(error, exceptions.Unauthenticated):
            message = "Authentication failed publishing to %s (attributes: %s): %s"
        elif isinstance(error, TimeoutError):
            message = "Timeout publishing to %s (attributes: %s): %s"
        else:
            message = "Unexpected error publishing to %s (attributes: %s): %s"

        logger.error(message, self._topic_path, sorted(attributes), error, exc_info=True)

    def close(self) -> None:
        """
        Flush queued messages and stop the publisher's background thread.
        Call once at application shutdown; the client can't publish afterwards.
        """
        if self._publisher is not None:
            self._publisher.stop()
            logger.info("Pub/Sub publisher client stopped")
