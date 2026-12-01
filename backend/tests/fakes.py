"""In-memory stand-ins for the Google Cloud SDK clients, limited to the calls of the suite."""

import copy
import json
from concurrent.futures import Future
from typing import Any

from google.api_core import exceptions


class FakeFirestore:
    """The stored documents, shared by the sync and the async client of one test."""

    def __init__(self) -> None:
        self.documents: dict[str, dict[str, Any]] = {}

    def get(self, path: str) -> dict[str, Any] | None:
        return copy.deepcopy(self.documents.get(path))


class FakeClient:
    def __init__(self, store: FakeFirestore, is_async: bool) -> None:
        self.store, self.is_async = store, is_async

    def collection(self, name: str) -> "FakeCollection":
        return FakeCollection(self, name)


class FakeCollection:
    def __init__(self, client: FakeClient, name: str) -> None:
        self._client, self._name = client, name

    def document(self, document_id: str) -> "FakeDocument":
        return FakeDocument(self._client, f"{self._name}/{document_id}")


class FakeSnapshot:
    def __init__(self, path: str, data: dict[str, Any] | None) -> None:
        self.id, self._data = path.rsplit("/", 1)[-1], data
        self.exists = data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return self._data


class FakeDocument:
    def __init__(self, client: FakeClient, path: str) -> None:
        self._client, self._path = client, path
        self.id = path.rsplit("/", 1)[-1]

    def get(self) -> Any:
        return self._run(self._get)

    def create(self, data: dict[str, Any]) -> Any:
        return self._run(self._create, data)

    def set(self, data: dict[str, Any]) -> Any:
        return self._run(self._set, data)

    def update(self, data: dict[str, Any]) -> Any:
        return self._run(self._update, data)

    def _run(self, call: Any, *args: Any) -> Any:
        """Answer at once in sync mode, through an awaitable in async mode."""
        if not self._client.is_async:
            return call(*args)

        async def reply() -> Any:
            return call(*args)

        return reply()

    def _get(self) -> FakeSnapshot:
        return FakeSnapshot(self._path, self._client.store.get(self._path))

    def _create(self, data: dict[str, Any]) -> None:
        if self._path in self._client.store.documents:
            raise exceptions.AlreadyExists(self._path)
        self._set(data)

    def _set(self, data: dict[str, Any]) -> None:
        self._client.store.documents[self._path] = copy.deepcopy(data)

    def _update(self, data: dict[str, Any]) -> None:
        if self._path not in self._client.store.documents:
            raise exceptions.NotFound(self._path)
        self._client.store.documents[self._path].update(copy.deepcopy(data))


class PublishSpy:
    """Records the Pub/Sub messages; while `down` is True, every publish fails."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.down = False

    def publish(self, topic: str, data: bytes, **attributes: str) -> Future:
        future: Future = Future()
        if self.down:
            future.set_exception(exceptions.ServiceUnavailable("Pub/Sub is down"))
        else:
            self.messages.append(json.loads(data))
            future.set_result("message-id")
        return future

    @staticmethod
    def topic_path(project: str, topic: str) -> str:
        return f"projects/{project}/topics/{topic}"
