"""In-memory stand-ins for the Google Cloud SDK clients, limited to the calls of the suite."""

import copy
import json
import re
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
    `files`: content by file id. A file also has metadata (`meta`: name, parents, createdTime,
    trashed) when it was added with `add_file` or created through the API; only those files
    are found by a search (`files.list` with `q`). Created files get a later `createdTime`
    than any added one. Without `orderBy`, a search answers the newest first: Drive promises
    no order, so the oldest is never found by chance.
    `read_only`: files the account may read but not edit: `capabilities.canEdit` is false and
    `files.update` answers 403 `insufficientFilePermissions`.
    `quota_exceeded`: the storage of the account is full: `files.update` and `files.create`
    answer 403 `storageQuotaExceeded`, while `canEdit` stays true.
    `files.get` without `alt=media` answers the metadata of the file, `capabilities` included,
    whatever `fields` selects; a search adds `capabilities` when its `fields` names it.
    """

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.google_sheets: set[str] = set()
        self.no_rights: set[str] = set()
        self.read_only: set[str] = set()
        self.quota_exceeded = False
        self.down = False
        self.downloads = 0
        self.meta: dict[str, dict[str, Any]] = {}
        self._created = 0

    def add_file(
        self, name: str, content: bytes, *, folder: str = "root", created_time: str,
        trashed: bool = False,
    ) -> str:
        """Put a named file in a folder (`root`: My Drive); returns its id."""
        file_id = f"added-{len(self.meta) + 1}"
        self.files[file_id] = content
        self.meta[file_id] = {
            "id": file_id, "name": name, "parents": [folder], "createdTime": created_time,
            "trashed": trashed, "mimeType": "text/csv",
        }
        return file_id

    def named(self, name: str) -> list[str]:
        """Ids of the files with this name, trashed included, oldest first."""
        found = [meta for meta in self.meta.values() if meta["name"] == name]
        return [meta["id"] for meta in sorted(found, key=lambda meta: meta["createdTime"])]

    def search(self, params: dict[str, list[str]]) -> tuple[Response, bytes]:
        """`files.list`: the files matching `q`, in `orderBy` order, at most `pageSize`."""
        if self.down:
            return self._error(503, "backendError", "Service unavailable.")
        matches = [meta for meta in self.meta.values() if _matches(meta, params.get("q", [""])[0])]
        matches.sort(key=lambda meta: meta["createdTime"], reverse=True)
        for key in reversed(params.get("orderBy", [""])[0].split(",")):
            if key.strip():
                field, *direction = key.split()
                if field not in ("createdTime", "modifiedTime", "name"):
                    raise AssertionError(f"unsupported Drive orderBy: {key}")
                sort_on = "createdTime" if field == "modifiedTime" else field
                matches.sort(key=lambda meta: meta[sort_on], reverse=direction == ["desc"])
        if "pageSize" in params:
            matches = matches[: int(params["pageSize"][0])]
        found = [copy.deepcopy(meta) for meta in matches]
        if "capabilities" in params.get("fields", [""])[0]:
            found = [{**meta, "capabilities": self._capabilities(meta["id"])} for meta in found]
        return self._json({"files": found})

    def metadata(self, file_id: str) -> tuple[Response, bytes]:
        """`files.get` without `alt=media`: the metadata of the file, capabilities included."""
        if self.down:
            return self._error(503, "backendError", "Service unavailable.")
        if file_id not in self.files:
            return self._error(404, "notFound", f"File not found: {file_id}.")
        meta = copy.deepcopy(self.meta.get(file_id, {"id": file_id}))
        return self._json({**meta, "capabilities": self._capabilities(file_id)})

    def _capabilities(self, file_id: str) -> dict[str, bool]:
        return {"canEdit": file_id not in self.read_only}

    def _storage_full(self) -> tuple[Response, bytes]:
        message = "The user's Drive storage quota has been exceeded."
        return self._error(403, "storageQuotaExceeded", message)

    def create(self, metadata: dict[str, Any], content: bytes) -> tuple[Response, bytes]:
        """`files.create` with an upload: a new file, in `parents` or else at the root."""
        if self.down:
            return self._error(503, "backendError", "Service unavailable.")
        if self.quota_exceeded:
            return self._storage_full()
        self._created += 1
        file_id = f"created-{self._created}"
        self.files[file_id] = content
        self.meta[file_id] = {
            "id": file_id, "name": metadata.get("name", "Untitled"),
            "parents": list(metadata.get("parents") or ["root"]),
            "createdTime": f"2099-01-01T00:00:{self._created:02d}.000Z",
            "trashed": False, "mimeType": metadata.get("mimeType", "text/csv"),
        }
        return self._json({"id": file_id})

    def update(self, file_id: str, content: bytes) -> tuple[Response, bytes]:
        """`files.update` with an upload: the content of an existing file is replaced."""
        if self.down:
            return self._error(503, "backendError", "Service unavailable.")
        if file_id not in self.files:
            return self._error(404, "notFound", f"File not found: {file_id}.")
        if file_id in self.read_only:
            message = "The user does not have sufficient permissions for this file."
            return self._error(403, "insufficientFilePermissions", message)
        if self.quota_exceeded:
            return self._storage_full()
        self.files[file_id] = content
        return self._json({"id": file_id})

    @staticmethod
    def _json(body: dict[str, Any]) -> tuple[Response, bytes]:
        return Response({"status": "200", "content-type": "application/json"}), json.dumps(body).encode()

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
        params = parse_qs(url.query)
        if method == "GET" and url.path == "/drive/v3/files":
            return self._drive.search(params)
        if method in ("POST", "PATCH") and url.path.startswith("/upload/drive/v3/files"):
            return self._upload(method, url.path, params, kwargs)
        if method == "GET" and url.path.startswith("/drive/v3/files/") and params.get("alt") != ["media"]:
            return self._drive.metadata(url.path.rsplit("/", 1)[-1])
        if method != "GET" or params.get("alt") != ["media"]:
            raise AssertionError(f"unexpected Drive call: {method} {uri}")
        if not self._used:
            self._used = True
            self._drive.downloads += 1
        return self._drive.answer(url.path.rsplit("/", 1)[-1])

    def _upload(
        self, method: str, path: str, params: dict[str, list[str]], kwargs: dict[str, Any]
    ) -> tuple[Response, bytes]:
        """`files.create` (POST) or `files.update` (PATCH) with a one-request upload."""
        body = kwargs.get("body") or b""
        body = body.encode() if isinstance(body, str) else body
        headers = {name.lower(): value for name, value in (kwargs.get("headers") or {}).items()}
        upload_type = params.get("uploadType", [""])[0]
        if upload_type == "multipart":
            metadata, content = _multipart(headers["content-type"], body)
        elif upload_type == "media":
            metadata, content = {}, body
        else:
            raise AssertionError(f"unsupported Drive upload type: {upload_type or 'none'}")
        if method == "POST" and path == "/upload/drive/v3/files":
            return self._drive.create(metadata, content)
        if method == "PATCH":
            return self._drive.update(path.rsplit("/", 1)[-1], content)
        raise AssertionError(f"unexpected Drive call: {method} {path}")


_QUERY_TERMS = [
    (re.compile(r"name\s*=\s*'((?:[^'\\]|\\.)*)'"), lambda meta, m: meta["name"] == _unquote(m[1])),
    (re.compile(r"'((?:[^'\\]|\\.)*)'\s+in\s+parents"), lambda meta, m: _unquote(m[1]) in meta["parents"]),
    (re.compile(r"trashed\s*=\s*(true|false)"), lambda meta, m: meta["trashed"] == (m[1] == "true")),
    (re.compile(r"mimeType\s*=\s*'([^']*)'"), lambda meta, m: meta["mimeType"] == m[1]),
    (re.compile(r"mimeType\s*!=\s*'([^']*)'"), lambda meta, m: meta["mimeType"] != m[1]),
]


def _unquote(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value)


def _matches(meta: dict[str, Any], query: str) -> bool:
    """A Drive search query made of terms joined by `and`: name, parent, trashed, mimeType."""
    for term in (t.strip() for t in re.split(r"\s+and\s+", query.strip(), flags=re.I) if t.strip()):
        for pattern, test in _QUERY_TERMS:
            found = pattern.fullmatch(term)
            if found:
                if not test(meta, found):
                    return False
                break
        else:
            raise AssertionError(f"unsupported Drive query term: {term}")
    return True


def _multipart(content_type: str, body: bytes) -> tuple[dict[str, Any], bytes]:
    """The JSON metadata and the content of a `multipart/related` upload."""
    boundary = re.search(r'boundary="?([^";]+)"?', content_type)
    if boundary is None:
        raise AssertionError(f"multipart upload without boundary: {content_type}")
    parts = body.split(b"--" + boundary[1].encode())[1:-1]
    payloads = []
    for part in parts:
        part = part[2:] if part.startswith(b"\r\n") else part[1:]
        crlf, lf = part.find(b"\r\n\r\n"), part.find(b"\n\n")
        if lf == -1 or -1 < crlf < lf:
            payload = part[crlf + 4:]
        else:
            payload = part[lf + 2:]
        payloads.append(payload[:-2] if payload.endswith(b"\r\n") else payload[:-1])
    metadata, content = payloads
    return json.loads(metadata), content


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


from google.cloud import tasks_v2  # noqa: E402  (appended with the Cloud Tasks fake, slice 4a)


class FakeCloudTasks:
    """The Cloud Tasks queue, answered below the SDK client that app/gcp/cloud_tasks builds.

    `tasks`: the tasks in the queue, by name, one per name (a second create with the same name is
    answered `AlreadyExists`, which the wrapper reads as "already enqueued"); each is a dict with
    `url`, `schedule_time` (aware UTC, or None) and `body` (the JSON body, decoded).
    `requests`: the name of every create request received, refused ones included.
    `down`: every create request is answered 503.
    """

    def __init__(self) -> None:
        self.tasks: dict[str, dict[str, Any]] = {}
        self.requests: list[str] = []
        self.down = False

    def create(self, task: tasks_v2.Task) -> tasks_v2.Task:
        self.requests.append(task.name)
        if self.down:
            raise exceptions.ServiceUnavailable("Cloud Tasks is down")
        if task.name in self.tasks:
            raise exceptions.AlreadyExists(f"task {task.name} already exists")
        self.tasks[task.name] = {
            "url": task.http_request.url,
            "schedule_time": task.schedule_time if "schedule_time" in task else None,
            "body": json.loads(task.http_request.body),
        }
        return tasks_v2.Task(name=task.name)


import threading  # noqa: E402  (appended with Firestore transactions and deletes, slice 4b)

_COMMIT_LOCK = threading.Lock()


def _reply(client: FakeClient, call: Any, *args: Any) -> Any:
    """Answer at once in sync mode, through an awaitable in async mode (as FakeDocument._run)."""
    if not client.is_async:
        return call(*args)

    async def reply() -> Any:
        return call(*args)

    return reply()


class FakeTransaction:
    """A Firestore transaction, driven by the SDK's own `transactional` / `async_transactional`
    decorators (they call `_begin`, `_commit`, `_rollback`, `_clean_up`).

    Reads made through the transaction (`ref.get(transaction=...)`, `get`, `get_all`) are
    remembered; writes (`create`, `set`, `update`, `delete`) are buffered and applied together
    at commit. If a document read has changed since (another job wrote it), the commit is
    answered `Aborted` and the decorator runs the function again, as Firestore does. At commit,
    `create` of an existing document fails with `AlreadyExists`, `update` of a missing one with
    `NotFound`, and nothing is written.
    """

    def __init__(self, client: FakeClient, max_attempts: int = 5, read_only: bool = False) -> None:
        self._client, self._max_attempts, self._read_only = client, max_attempts, read_only
        self._id: bytes | None = None
        self._begun = 0
        self._reads: dict[str, dict[str, Any] | None] = {}
        self._writes: list[tuple[str, str, dict[str, Any] | None]] = []

    @property
    def in_progress(self) -> bool:
        return self._id is not None

    def _clean_up(self) -> None:
        self._id, self._reads, self._writes = None, {}, []

    def _begin(self, retry_id: bytes | None = None) -> Any:
        def begin() -> None:
            if self.in_progress:
                raise ValueError("transaction already begun")
            self._begun += 1
            self._id = f"transaction-{id(self)}-{self._begun}".encode()

        return _reply(self._client, begin)

    def _commit(self) -> Any:
        return _reply(self._client, self._apply)

    def _rollback(self) -> Any:
        return _reply(self._client, self._clean_up)

    def _read(self, path: str) -> FakeSnapshot:
        data = self._client.store.get(path)
        self._reads.setdefault(path, copy.deepcopy(data))
        return FakeSnapshot(path, data)

    def get(self, ref: "FakeDocument", **kwargs: Any) -> Any:
        """A stream of one snapshot: an iterator in sync mode, an async iterator in async mode."""
        return self.get_all([ref])

    def get_all(self, refs: list["FakeDocument"], **kwargs: Any) -> Any:
        if not self._client.is_async:
            return iter([self._read(ref._path) for ref in refs])

        async def stream_of(snapshots: list[FakeSnapshot]) -> Any:
            for snapshot in snapshots:
                yield snapshot

        async def reply() -> Any:
            return stream_of([self._read(ref._path) for ref in refs])

        return reply()

    def create(self, ref: "FakeDocument", data: dict[str, Any]) -> None:
        self._writes.append(("create", ref._path, copy.deepcopy(data)))

    def set(self, ref: "FakeDocument", data: dict[str, Any], merge: bool = False) -> None:
        self._writes.append(("merge" if merge else "set", ref._path, copy.deepcopy(data)))

    def update(self, ref: "FakeDocument", data: dict[str, Any], **kwargs: Any) -> None:
        self._writes.append(("update", ref._path, copy.deepcopy(data)))

    def delete(self, ref: "FakeDocument", **kwargs: Any) -> None:
        self._writes.append(("delete", ref._path, None))

    def _apply(self) -> list[Any]:
        if not self.in_progress:
            raise ValueError("no transaction in progress")
        documents = self._client.store.documents
        with _COMMIT_LOCK:
            for path, seen in self._reads.items():
                if documents.get(path) != seen:
                    raise exceptions.Aborted(f"{path} changed during the transaction")
            after: dict[str, dict[str, Any] | None] = {}
            for kind, path, data in self._writes:
                current = after[path] if path in after else copy.deepcopy(documents.get(path))
                if kind == "create" and current is not None:
                    raise exceptions.AlreadyExists(path)
                if kind == "update" and current is None:
                    raise exceptions.NotFound(path)
                if kind in ("update", "merge") and current is not None:
                    after[path] = {**current, **(data or {})}
                else:
                    after[path] = data
            for path, data in after.items():
                if data is None:
                    documents.pop(path, None)
                else:
                    documents[path] = data
        self._clean_up()
        return []


def _transaction(self: FakeClient, **kwargs: Any) -> FakeTransaction:
    return FakeTransaction(self, **kwargs)


def _get_document(self: FakeDocument, transaction: FakeTransaction | None = None, **kwargs: Any) -> Any:
    """`get()` as before; `get(transaction=...)` reads through the transaction."""
    if transaction is None:
        return self._run(self._get)
    return self._run(transaction._read, self._path)


def _delete_document(self: FakeDocument, **kwargs: Any) -> Any:
    """Firestore's `delete()`: removes the document; deleting a missing one is not an error."""
    return self._run(lambda: self._client.store.documents.pop(self._path, None) and None)


FakeClient.transaction = _transaction  # type: ignore[attr-defined]
FakeDocument.get = _get_document  # type: ignore[method-assign]
FakeDocument.delete = _delete_document  # type: ignore[attr-defined]


from collections.abc import Iterable  # noqa: E402  (appended with queries and the LLM fake, slice 5a)

import httpx  # noqa: E402

_OPERATORS: dict[str, Any] = {
    "==": lambda field, value: field == value,
    "!=": lambda field, value: field != value,
    "<": lambda field, value: field is not None and field < value,
    "<=": lambda field, value: field is not None and field <= value,
    ">": lambda field, value: field is not None and field > value,
    ">=": lambda field, value: field is not None and field >= value,
    "in": lambda field, value: field in value,
}


class FakeQuery:
    """A Firestore query on one collection: `where(filter=FieldFilter(...))`, `select`, `limit`,
    then `stream()` (an iterator in sync mode, an async iterator in async mode) or `get()`.
    Documents come in id order; `select` keeps the whole document (the callers read ids only).
    """

    def __init__(
        self, client: FakeClient, name: str, filters: tuple[Any, ...] = (), size: int | None = None
    ) -> None:
        self._client, self._name, self._filters, self._size = client, name, filters, size

    def where(self, *args: Any, filter: Any = None, **kwargs: Any) -> "FakeQuery":
        if filter is None or filter.op_string not in _OPERATORS:
            raise NotImplementedError("FakeQuery supports where(filter=FieldFilter(...)) only")
        return FakeQuery(self._client, self._name, (*self._filters, filter), self._size)

    def select(self, field_paths: Iterable[str]) -> "FakeQuery":
        return self

    def limit(self, count: int) -> "FakeQuery":
        return FakeQuery(self._client, self._name, self._filters, count)

    def _snapshots(self) -> list[FakeSnapshot]:
        documents = self._client.store.documents
        found = [
            FakeSnapshot(path, copy.deepcopy(data))
            for path, data in sorted(documents.items())
            if path.rsplit("/", 1)[0] == self._name
            and all(
                _OPERATORS[f.op_string](data.get(f.field_path), f.value) for f in self._filters
            )
        ]
        return found if self._size is None else found[: self._size]

    def stream(self, *args: Any, **kwargs: Any) -> Any:
        if not self._client.is_async:
            return iter(self._snapshots())

        async def stream_of(snapshots: list[FakeSnapshot]) -> Any:
            for snapshot in snapshots:
                yield snapshot

        return stream_of(self._snapshots())

    def get(self, *args: Any, **kwargs: Any) -> Any:
        return _reply(self._client, self._snapshots)


class FakeBatch:
    """A Firestore write batch: writes buffered, applied together at `commit()`."""

    def __init__(self, client: FakeClient) -> None:
        self._client = client
        self._writes: list[tuple[str, "FakeDocument", dict[str, Any] | None]] = []

    def create(self, ref: "FakeDocument", data: dict[str, Any]) -> None:
        self._writes.append(("create", ref, data))

    def set(self, ref: "FakeDocument", data: dict[str, Any], merge: bool = False) -> None:
        self._writes.append(("merge" if merge else "set", ref, data))

    def update(self, ref: "FakeDocument", data: dict[str, Any], **kwargs: Any) -> None:
        self._writes.append(("update", ref, data))

    def delete(self, ref: "FakeDocument", **kwargs: Any) -> None:
        self._writes.append(("delete", ref, None))

    def _apply(self) -> list[Any]:
        documents = self._client.store.documents
        for kind, ref, data in self._writes:
            if kind == "create":
                ref._create(data)
            elif kind == "set":
                ref._set(data)
            elif kind == "update":
                ref._update(data)
            elif kind == "merge":
                documents[ref._path] = {**documents.get(ref._path, {}), **copy.deepcopy(data)}
            else:
                documents.pop(ref._path, None)
        self._writes = []
        return []

    def commit(self, *args: Any, **kwargs: Any) -> Any:
        return _reply(self._client, self._apply)


def _collection_query(self: FakeCollection) -> FakeQuery:
    return FakeQuery(self._client, self._name)


def _get_all(self: FakeClient, refs: list["FakeDocument"], **kwargs: Any) -> Any:
    """Snapshots of these documents: an iterator in sync mode, an async iterator in async mode."""
    snapshots = [ref._get() for ref in refs]
    if not self.is_async:
        return iter(snapshots)

    async def stream_of() -> Any:
        for snapshot in snapshots:
            yield snapshot

    return stream_of()


FakeCollection.where = lambda self, *a, **k: _collection_query(self).where(*a, **k)  # type: ignore[attr-defined]
FakeCollection.select = lambda self, *a, **k: _collection_query(self).select(*a, **k)  # type: ignore[attr-defined]
FakeCollection.limit = lambda self, *a, **k: _collection_query(self).limit(*a, **k)  # type: ignore[attr-defined]
FakeCollection.stream = lambda self, *a, **k: _collection_query(self).stream(*a, **k)  # type: ignore[attr-defined]
FakeCollection.get = lambda self, *a, **k: _collection_query(self).get(*a, **k)  # type: ignore[attr-defined]
FakeClient.batch = lambda self: FakeBatch(self)  # type: ignore[attr-defined]
FakeClient.get_all = _get_all  # type: ignore[attr-defined]


class FakeOpenAI:
    """OpenAI's Responses API (`POST /v1/responses`), answered below the real `openai` SDK: the
    SDK builds the request and parses the answer itself (structured output, usage, errors).

    `answers`: company name -> the structured output `{email, source_url}` the AI returns for a
    request whose input mentions that company; no match: `{email: null, source_url: null}`.
    `calls`: every request received, as dicts with `model`, `tools` (the tool types),
    `max_output_tokens` and `input` (the input as text).
    `clients`: the options of every SDK client built (`max_retries`, `timeout`).
    """

    NOTHING_FOUND = {"email": None, "source_url": None}

    def __init__(self) -> None:
        self.answers: dict[str, dict[str, str | None]] = {}
        self.calls: list[dict[str, Any]] = []
        self.clients: list[dict[str, Any]] = []

    def answer(self, company: str, email: str | None, source_url: str | None) -> None:
        """The AI answers this address and source page for this company."""
        self.answers[company] = {"email": email, "source_url": source_url}

    def searched(self, company: str) -> int:
        """Number of requests made for this company."""
        return sum(company in call["input"] for call in self.calls)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Stand-in for the HTTP transport of the SDK client."""
        if request.method != "POST" or not request.url.path.endswith("/responses"):
            raise AssertionError(f"unexpected OpenAI call: {request.method} {request.url}")
        body = json.loads(request.content)
        text = json.dumps(body.get("input"), ensure_ascii=False)
        self.calls.append({
            "model": body.get("model"),
            "tools": [tool.get("type") for tool in body.get("tools") or []],
            "max_output_tokens": body.get("max_output_tokens"),
            "input": text,
        })
        output = next(
            (found for company, found in self.answers.items() if company in text),
            self.NOTHING_FOUND,
        )
        return httpx.Response(200, json=self._response(body, json.dumps(output), len(self.calls)))

    @staticmethod
    def _response(body: dict[str, Any], text: str, number: int) -> dict[str, Any]:
        """A completed response, as recorded from the API: a web search, then the message."""
        return {
            "id": f"resp_test_{number}", "object": "response", "created_at": 1765270800,
            "status": "completed", "model": body.get("model"), "parallel_tool_calls": True,
            "tool_choice": "auto", "tools": body.get("tools") or [],
            "output": [
                {
                    "type": "web_search_call", "id": f"ws_test_{number}", "status": "completed",
                    "action": {"type": "search", "query": "company contact"},
                },
                {
                    "type": "message", "id": f"msg_test_{number}", "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
                },
            ],
            "usage": {
                "input_tokens": 120, "input_tokens_details": {"cached_tokens": 0},
                "output_tokens": 30, "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 150,
            },
        }


class FakePages:
    """The web pages the AI cites, as the job's page fetcher sees them.

    `pages`: url -> page text; any other url is not fetched (None, as on a refusal or error).
    `fetched`: every url asked, in order.
    """

    def __init__(self) -> None:
        self.pages: dict[str, str] = {}
        self.fetched: list[str] = []

    async def fetch(self, url: str) -> str | None:
        self.fetched.append(url)
        return self.pages.get(url)


import ipaddress  # noqa: E402  (appended with the OpenAI troubles and the fake web, slice 5b)
from collections.abc import AsyncIterator  # noqa: E402


class OpenAITrouble:
    """Errors and invalid outputs answered in place of FakeOpenAI's answers, once installed as its
    HTTP handler (`llm_trouble` fixture). Every request is still recorded in `FakeOpenAI.calls`.

    `failing`: company name -> `(status, type, code)`: a request whose input mentions that company
    is answered this OpenAI error, e.g. `(429, "requests", "rate_limit_exceeded")`.
    `error`: `(status, type, code)` answered to every request.
    `invalid`: every answer is a completed response whose text is not the structured output.
    """

    INVALID_TEXT = "Je n'ai pas pu trouver d'adresse fiable pour cette entreprise."

    def __init__(self, llm: FakeOpenAI) -> None:
        self._answer = llm.handle
        self._llm = llm
        self.failing: dict[str, tuple[int, str, str]] = {}
        self.error: tuple[int, str, str] | None = None
        self.invalid = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        answer = self._answer(request)
        body = json.loads(request.content)
        text = json.dumps(body.get("input"), ensure_ascii=False)
        error = self.error or next(
            (found for company, found in self.failing.items() if company in text), None
        )
        if error is not None:
            status, kind, code = error
            detail = {"message": f"OpenAI error: {code}.", "type": kind, "param": None, "code": code}
            return httpx.Response(status, json={"error": detail}, headers={"x-request-id": "req_test"})
        if self.invalid:
            number = len(self._llm.calls)
            return httpx.Response(200, json=FakeOpenAI._response(body, self.INVALID_TEXT, number))
        return answer


class FakeWeb:
    """The web as the httpx page fetcher sees it: names resolved by `resolve` (installed in place
    of `app.core.web_page.resolve`) and pages served below httpx's default transport.

    `hosts`: host name -> the IP addresses it resolves to; an IP written as the host resolves to
    itself; any other name does not resolve (OSError).
    `routes`: url -> the answer served there, made by `page`, `redirect` or `big_page`; any other
    url is answered 404.
    `resolved`: every host name resolved, in order. `requested`: every url requested, in order.
    """

    def __init__(self) -> None:
        self.hosts: dict[str, list[str]] = {}
        self.routes: dict[str, Any] = {}
        self.resolved: list[str] = []
        self.requested: list[str] = []

    def page(self, url: str, text: str) -> None:
        """A page served at once, as HTML text."""
        self.routes[url] = lambda: httpx.Response(
            200, headers={"content-type": "text/html; charset=utf-8"}, content=text.encode()
        )

    def redirect(self, url: str, to: str) -> None:
        """A 302 redirect from `url` to the absolute url `to`."""
        self.routes[url] = lambda: httpx.Response(302, headers={"location": to})

    def big_page(self, url: str, text: str, size: int) -> None:
        """A page of `size` bytes starting with `text`, streamed in chunks with no length header
        (the fetcher can only know its size by counting what it reads).
        """

        async def chunks() -> AsyncIterator[bytes]:
            head = text.encode()
            yield head
            left = size - len(head)
            while left > 0:
                chunk = min(left, 64 * 1024)
                yield b" " * chunk
                left -= chunk

        self.routes[url] = lambda: httpx.Response(
            200, headers={"content-type": "text/html; charset=utf-8"}, content=chunks()
        )

    async def resolve(self, host: str) -> list[str]:
        """Stand-in for `app.core.web_page.resolve`: the IP addresses of a host name."""
        self.resolved.append(host)
        try:
            return [str(ipaddress.ip_address(host.strip("[]")))]
        except ValueError:
            pass
        if host not in self.hosts:
            raise OSError(f"name does not resolve: {host}")
        return list(self.hosts[host])

    def serve(self, request: httpx.Request) -> httpx.Response:
        """The answer to one HTTP request, whatever its method."""
        url = str(request.url)
        self.requested.append(url)
        route = self.routes.get(url)
        if route is None:
            return httpx.Response(404, headers={"content-type": "text/html"}, content=b"Not found")
        response = route()
        response.request = request
        return response


class OpenAIRecovering(OpenAITrouble):
    """OpenAITrouble whose per-company errors last a number of requests only (`llm_recovering`).

    `times`: company name -> how many requests mentioning it are answered its `failing` error;
    the requests after those are answered normally.
    """

    def __init__(self, llm: FakeOpenAI) -> None:
        super().__init__(llm)
        self.times: dict[str, int] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        text = json.dumps(json.loads(request.content).get("input"), ensure_ascii=False)
        for company in [name for name in self.failing if name in text and name in self.times]:
            if self.times[company] <= 0:
                del self.failing[company]
            self.times[company] -= 1
        return super().handle(request)
