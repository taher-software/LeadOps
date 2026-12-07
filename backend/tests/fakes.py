"""In-memory stand-ins for the Google Cloud SDK clients, limited to the calls of the suite."""

import copy
import json
from concurrent.futures import Future
from typing import Any
from urllib.parse import parse_qs, urlsplit

from google.api_core import exceptions
from httplib2 import Response
from requests import Response as HttpResponse
from requests.structures import CaseInsensitiveDict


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


class FakeDrive:
    """Files of the Drive account. `down`: every call fails; `downloads`: downloads started.

    The retries made by the SDK inside one download are not counted as downloads.
    """

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.google_sheets: set[str] = set()
        self.no_rights: set[str] = set()
        self.down = False
        self.downloads = 0

    def connect(self, credentials: Any, http: Any = None) -> "FakeDriveConnection":
        return FakeDriveConnection(self)

    def answer(self, file_id: str) -> tuple[Response, bytes]:
        if self.down:
            return self._error(503, "backendError", "Service unavailable.")
        if file_id in self.google_sheets:
            message = "Only files with binary content can be downloaded."
            return self._error(403, "fileNotDownloadable", message)
        if file_id in self.no_rights:
            message = "The user does not have sufficient permissions for this file."
            return self._error(403, "insufficientFilePermissions", message)
        if file_id not in self.files:
            return self._error(404, "notFound", f"File not found: {file_id}.")
        content = self.files[file_id]
        return Response({"status": "200", "content-length": str(len(content))}), content

    @staticmethod
    def _error(code: int, reason: str, message: str) -> tuple[Response, bytes]:
        detail = {"domain": "global", "reason": reason, "message": message}
        body = {"error": {"code": code, "message": message, "errors": [detail]}}
        headers = {"status": str(code), "content-type": "application/json"}
        return Response(headers), json.dumps(body).encode()


class FakeDriveConnection:
    """One HTTP connection of the SDK: `DriveClient` opens a new one for each download."""

    def __init__(self, drive: FakeDrive) -> None:
        self._drive, self._used = drive, False

    def request(self, uri: str, method: str = "GET", **kwargs: Any) -> tuple[Response, bytes]:
        url = urlsplit(uri)
        if method != "GET" or parse_qs(url.query).get("alt") != ["media"]:
            raise AssertionError(f"unexpected Drive call: {method} {uri}")
        if not self._used:
            self._used = True
            self._drive.downloads += 1
        return self._drive.answer(url.path.rsplit("/", 1)[-1])


class FakeResend:
    """Resend's email API, answered below the `resend` SDK, which raises its own errors.

    `calls`: every send request received, retries included, as dicts with `to`, `from`,
    `subject`, `html` and `idempotency_key`.
    `sent`: the addresses really emailed. A key already accepted, sent again with the same
    email, gets the first answer and sends nothing, as Resend does for 24 h.
    `refused`: addresses answered 422 `validation_error` (refused for this address).
    `error`: `(status, name)` answered to every request, e.g. `(401, "missing_api_key")`.
    `down_after`: once this many emails were sent, any new email is answered 500.
    """

    API = "https://api.resend.com/emails"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.sent: list[str] = []
        self.refused: set[str] = set()
        self.error: tuple[int, str] | None = None
        self.down_after: int | None = None
        self._accepted: dict[str, tuple[dict[str, Any], str]] = {}

    def request(self, method: str, url: str, **kwargs: Any) -> HttpResponse:
        """Stand-in for `requests.Session.request`, the HTTP call of the SDK."""
        if method.upper() != "POST" or url != self.API:
            raise AssertionError(f"unexpected HTTP call: {method} {url}")
        params, headers = kwargs.get("json") or {}, kwargs.get("headers") or {}
        to = params.get("to")
        email = {
            "to": to[0] if isinstance(to, list) and len(to) == 1 else to,
            "from": params.get("from"),
            "subject": params.get("subject"),
            "html": params.get("html"),
        }
        key = headers.get("Idempotency-Key")
        self.calls.append({**email, "idempotency_key": key})
        if self.error is not None:
            return self._error(*self.error)
        if key is not None and key in self._accepted:
            first, message_id = self._accepted[key]
            if first != email:
                return self._error(409, "invalid_idempotent_request")
            return self._answer(200, {"id": message_id})
        if email["to"] in self.refused:
            return self._error(422, "validation_error")
        if self.down_after is not None and len(self.sent) >= self.down_after:
            return self._error(500, "application_error")
        self.sent.append(email["to"])
        message_id = f"email-{len(self.sent)}"
        if key is not None:
            self._accepted[key] = (email, message_id)
        return self._answer(200, {"id": message_id})

    def _error(self, status: int, name: str) -> HttpResponse:
        body = {"statusCode": status, "name": name, "message": f"Resend error: {name}."}
        return self._answer(status, body)

    @staticmethod
    def _answer(status: int, body: dict[str, Any]) -> HttpResponse:
        response = HttpResponse()
        response.status_code = status
        response._content = json.dumps(body).encode()
        response.headers = CaseInsensitiveDict({"content-type": "application/json"})
        return response
