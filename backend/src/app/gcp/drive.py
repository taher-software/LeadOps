"""
Google Drive wrapper usable in synchronous or asynchronous mode, acting as one Google user.

    drive = DriveClient(client_id, client_secret, refresh_token, default_folder_id="1AbC...")
    async_drive = DriveClient(..., is_async=True)

    file_id = drive.upload(pdf_bytes, "proposal.pdf", mime_type="application/pdf")
    content = await async_drive.download(file_id)
    same_name = drive.find_files("proposal.pdf")          # ids, oldest first
    if drive.can_edit(file_id):
        drive.update(file_id, new_bytes, mime_type="application/pdf")

Identity: the client authenticates as a Google user (for example a personal
Gmail account) through an OAuth refresh token, not as a service account.
Service accounts have no Drive storage quota and cannot own files, so they
cannot create files in a personal My Drive. Files uploaded here are owned by
that user and count against their quota, and every file the user can open can
be downloaded.

Getting the refresh token (once, see `scripts/drive_oauth_consent.py`):
create an OAuth client of type "Desktop app" in the GCP console, run the
script, consent with the Google account, then put the printed token in
`DRIVE_REFRESH_TOKEN`. Publish the OAuth consent screen ("In production"):
while it is in "Testing", Google expires refresh tokens after 7 days. The
token stops working if the user revokes access or changes their password.

Retries: transient Drive errors (429, 5xx, 403 rate limits) are retried a few
times inside a call. Duplicate protection is the caller's job: calling `upload` twice creates
two files. To keep one file under a fixed name, look it up with `find_files`
and replace its content with `update`.
"""

import asyncio
import io
import json
import logging
from collections.abc import Awaitable
from typing import Any

import google_auth_httplib2
import httplib2
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

logger = logging.getLogger(__name__)

# A method's return value: the result itself in sync mode, an awaitable of it in async mode.
type Result[T] = T | Awaitable[T]

# Full Drive access: needed to download any file of the user, not only files this app created.
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
TOKEN_URI = "https://oauth2.googleapis.com/token"

# Retries of a transient error (429, 5xx) within one call, with the SDK's exponential backoff.
_NUM_RETRIES = 3
# Above this size an upload is resumable (sent in chunks); below it, one multipart request.
_RESUMABLE_THRESHOLD = 5 * 1024 * 1024
_CHUNK_SIZE = 10 * 1024 * 1024
# Files per page of a search (Drive allows up to 1000).
_PAGE_SIZE = 100


# 403 reasons that mean "slow down", not "refused": they stay a transient `HttpError`.
_RATE_LIMIT_REASONS = frozenset({"userRateLimitExceeded", "rateLimitExceeded"})


class DriveFileError(Exception):
    """
    Drive refuses a file operation for a reason a retry does not fix: the file
    is unknown or not visible (404), or the request is refused (403: missing
    rights, storage quota full, Google Docs or Sheets file). A 403 rate limit
    is not one: it stays an `HttpError`.

    `status_code` is 403 or 404. The message holds the status code and the file
    or folder ID only. The Drive error is the `__cause__`.
    """

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class DriveClient:
    """
    Thin wrapper around the Drive v3 API for uploading, downloading, finding
    and updating files.

    With `is_async=False` (the default), the methods block until
    Drive answers: use them from plain `def` code. With `is_async=True`, they
    return awaitables and run the SDK (which is blocking) in a worker thread:
    use them from `async def` code. Both modes apply the same validation and
    raise the same errors.

    The Drive service object is created lazily on first use and can be
    injected, so importing or instantiating this class never contacts Google
    and tests can pass a fake service. Each call gets its own HTTP connection,
    because the SDK's transport is not thread-safe.

    Errors are logged, then raised: `DriveFileError` for a download, an
    update or a capability read answered 404 (the file doesn't exist or isn't
    visible to the user) or 403 (missing permission, storage quota, or a Google
    Docs file, which has no binary content to download), and for an upload
    answered 403; unchanged otherwise: `HttpError` for any other Drive error
    (403 rate limits included), `RefreshError` if Google rejects the refresh
    token.
    Invalid arguments raise `ValueError`.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        default_folder_id: str | None = None,
        is_async: bool = False,
        service: Any = None,
        timeout: float = 60.0,
    ):
        """
        Args:
            client_id: OAuth client ID ("Desktop app" client of the GCP project)
            client_secret: Secret of that OAuth client
            refresh_token: Refresh token of the Google user to act as
            default_folder_id: Folder that uploads go to when `upload` gets no
                `folder_id`. Omit to upload to the root of the user's My Drive.
            is_async: False (default) for blocking calls, True for calls that
                must be awaited
            service: An already-built Drive v3 service (or a test double). If
                omitted, one is built on first use.
            timeout: Seconds to wait for each HTTP request to Drive
        """
        for name, value in (
            ("client_id", client_id),
            ("client_secret", client_secret),
            ("refresh_token", refresh_token),
        ):
            if not value or not isinstance(value, str):
                raise ValueError(f"{name} must be a non-empty string")
        if default_folder_id is not None and not default_folder_id:
            raise ValueError("default_folder_id must be a non-empty string")
        if timeout <= 0:
            raise ValueError("timeout must be positive")

        self._credentials = Credentials(
            token=None,
            refresh_token=refresh_token,
            client_id=client_id,
            client_secret=client_secret,
            token_uri=TOKEN_URI,
            scopes=[DRIVE_SCOPE],
        )
        self._default_folder_id = default_folder_id
        self._is_async = is_async
        self._service = service
        self._timeout = timeout

    @property
    def is_async(self) -> bool:
        """True if the methods return awaitables, False if they return results directly."""
        return self._is_async

    @property
    def service(self) -> Any:
        """The underlying Drive v3 service, built on first use (no network call)."""
        if self._service is None:
            logger.info("Initializing Drive client (%s)", "async" if self._is_async else "sync")
            # Built offline from the discovery document bundled with the SDK.
            self._service = build("drive", "v3", credentials=self._credentials, cache_discovery=False)
        return self._service

    def upload(
        self,
        data: bytes,
        name: str,
        *,
        mime_type: str = "application/octet-stream",
        folder_id: str | None = None,
    ) -> Result[str]:
        """
        Create a new file in the user's Drive.

        Args:
            data: File content
            name: File name shown in Drive (Drive allows duplicate names)
            mime_type: Content type, e.g. `application/pdf`
            folder_id: Parent folder; defaults to `default_folder_id`, then to
                the root of My Drive

        Returns:
            str: The new file's ID (an awaitable of it in async mode).

        Raises:
            ValueError: If an argument is invalid
            DriveFileError: If Drive answers 403 (missing rights on the folder,
                storage quota full)
            HttpError: For any other Drive error (e.g. 404 unknown folder)
            RefreshError: If the refresh token is rejected
        """
        if not isinstance(data, bytes):
            raise ValueError("data must be bytes")
        if not name or not isinstance(name, str):
            raise ValueError("name must be a non-empty string")
        if not mime_type or not isinstance(mime_type, str):
            raise ValueError("mime_type must be a non-empty string")
        if folder_id is not None and not folder_id:
            raise ValueError("folder_id must be a non-empty string")

        parent = folder_id or self._default_folder_id
        if self._is_async:
            return asyncio.to_thread(self._upload, data, name, mime_type, parent)
        return self._upload(data, name, mime_type, parent)

    def download(self, file_id: str) -> Result[bytes]:
        """
        Read the binary content of a file the user can open.

        Google Docs, Sheets and Slides have no binary content and cannot be
        downloaded this way (Drive answers 403 `fileNotDownloadable`).

        Args:
            file_id: Drive file ID (the part after `/d/` in a file link)

        Returns:
            bytes: The file content (an awaitable of it in async mode).

        Raises:
            ValueError: If `file_id` is empty
            DriveFileError: If Drive answers 404 (unknown file) or 403 (refused)
            HttpError: For any other Drive error
            RefreshError: If the refresh token is rejected
        """
        if not file_id or not isinstance(file_id, str):
            raise ValueError("file_id must be a non-empty string")
        if self._is_async:
            return asyncio.to_thread(self._download, file_id)
        return self._download(file_id)

    def find_files(self, name: str, folder_id: str | None = None) -> Result[list[str]]:
        """
        List the files with exactly this name in one folder, not in the trash.

        Drive allows several files with the same name: all of them are
        returned, so that the caller can detect a duplicate. Sub-folders are
        not searched.

        Args:
            name: Exact file name (quotes and backslashes are escaped here)
            folder_id: Folder to search; defaults to `default_folder_id`, then
                to the root of My Drive (the same folder `upload` writes to)

        Returns:
            list[str]: The file IDs, oldest first (by creation time); empty
            when there is none (an awaitable of it in async mode).

        Raises:
            ValueError: If an argument is invalid
            HttpError: If Drive refuses the search (e.g. 404 unknown folder)
            RefreshError: If the refresh token is rejected
        """
        if not name or not isinstance(name, str):
            raise ValueError("name must be a non-empty string")
        if folder_id is not None and not folder_id:
            raise ValueError("folder_id must be a non-empty string")

        parent = folder_id or self._default_folder_id or "root"
        if self._is_async:
            return asyncio.to_thread(self._find_files, name, parent)
        return self._find_files(name, parent)

    def can_edit(self, file_id: str) -> Result[bool]:
        """
        Tell whether the user may change the content of a file.

        Reads the file's `capabilities/canEdit`: false when the file is shared
        to the user as a viewer or commenter. A full storage quota does not
        make it false: `update` then answers 403 anyway.

        Args:
            file_id: Drive file ID

        Returns:
            bool: True when the user can edit the file (an awaitable of it in
            async mode).

        Raises:
            ValueError: If `file_id` is empty
            DriveFileError: If Drive answers 404 (unknown file) or 403 (refused)
            HttpError: For any other Drive error
            RefreshError: If the refresh token is rejected
        """
        if not file_id or not isinstance(file_id, str):
            raise ValueError("file_id must be a non-empty string")
        if self._is_async:
            return asyncio.to_thread(self._can_edit, file_id)
        return self._can_edit(file_id)

    def update(
        self, file_id: str, data: bytes, mime_type: str = "application/octet-stream"
    ) -> Result[str]:
        """
        Replace the content of an existing file; its ID, name and folder stay the same.

        Args:
            file_id: Drive file ID
            data: New content (the whole file)
            mime_type: Content type, e.g. `text/csv`

        Returns:
            str: The file ID (an awaitable of it in async mode).

        Raises:
            ValueError: If an argument is invalid
            DriveFileError: If Drive answers 404 (unknown file) or 403 (refused)
            HttpError: For any other Drive error
            RefreshError: If the refresh token is rejected
        """
        if not file_id or not isinstance(file_id, str):
            raise ValueError("file_id must be a non-empty string")
        if not isinstance(data, bytes):
            raise ValueError("data must be bytes")
        if not mime_type or not isinstance(mime_type, str):
            raise ValueError("mime_type must be a non-empty string")
        if self._is_async:
            return asyncio.to_thread(self._update, file_id, data, mime_type)
        return self._update(file_id, data, mime_type)

    def _http(self) -> google_auth_httplib2.AuthorizedHttp:
        """A fresh authorized connection: the SDK's httplib2 transport must not be shared across threads."""
        return google_auth_httplib2.AuthorizedHttp(self._credentials, http=httplib2.Http(timeout=self._timeout))

    def _upload(self, data: bytes, name: str, mime_type: str, parent: str | None) -> str:
        metadata: dict[str, Any] = {"name": name}
        if parent:
            metadata["parents"] = [parent]
        resumable = len(data) > _RESUMABLE_THRESHOLD
        media = MediaIoBaseUpload(
            io.BytesIO(data),
            mimetype=mime_type,
            resumable=resumable,
            chunksize=_CHUNK_SIZE if resumable else -1,
        )
        request = self.service.files().create(
            body=metadata, media_body=media, fields="id", supportsAllDrives=True
        )
        try:
            created = request.execute(http=self._http(), num_retries=_NUM_RETRIES)
        except Exception as e:
            self._log_failure(e, "uploading to folder", parent or "root")
            _raise_if_refused(e, "uploading to folder", parent or "root", statuses=(403,))
            raise
        # File names may hold personal data: only IDs and sizes are logged.
        logger.info("Uploaded Drive file %s (%d bytes, folder %s)", created["id"], len(data), parent or "root")
        return str(created["id"])

    def _download(self, file_id: str) -> bytes:
        request = self.service.files().get_media(fileId=file_id, supportsAllDrives=True)
        request.http = self._http()
        buffer = io.BytesIO()
        downloader = MediaIoBaseDownload(buffer, request, chunksize=_CHUNK_SIZE)
        try:
            done = False
            while not done:
                _, done = downloader.next_chunk(num_retries=_NUM_RETRIES)
        except Exception as e:
            self._log_failure(e, "downloading file", file_id)
            _raise_if_refused(e, "downloading file", file_id)
            raise
        content = buffer.getvalue()
        logger.info("Downloaded Drive file %s (%d bytes)", file_id, len(content))
        return content

    def _find_files(self, name: str, parent: str) -> list[str]:
        query = f"name = '{_quote(name)}' and '{_quote(parent)}' in parents and trashed = false"
        found: list[str] = []
        page_token: str | None = None
        try:
            while True:
                request = self.service.files().list(
                    q=query,
                    orderBy="createdTime",
                    pageSize=_PAGE_SIZE,
                    pageToken=page_token,
                    fields="nextPageToken, files(id)",
                    spaces="drive",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                page = request.execute(http=self._http(), num_retries=_NUM_RETRIES)
                found.extend(str(item["id"]) for item in page.get("files", []))
                page_token = page.get("nextPageToken")
                if not page_token:
                    break
        except Exception as e:
            self._log_failure(e, "searching folder", parent)
            raise
        # The searched name may hold personal data: only the folder and the count are logged.
        logger.info("Searched Drive folder %s by name: %d file(s) found", parent, len(found))
        return found

    def _can_edit(self, file_id: str) -> bool:
        request = self.service.files().get(
            fileId=file_id, fields="capabilities/canEdit", supportsAllDrives=True
        )
        try:
            metadata = request.execute(http=self._http(), num_retries=_NUM_RETRIES)
        except Exception as e:
            self._log_failure(e, "reading the capabilities of file", file_id)
            _raise_if_refused(e, "reading the capabilities of file", file_id)
            raise
        can_edit = bool(metadata.get("capabilities", {}).get("canEdit", False))
        logger.info("Read Drive file %s capabilities (canEdit=%s)", file_id, can_edit)
        return can_edit

    def _update(self, file_id: str, data: bytes, mime_type: str) -> str:
        resumable = len(data) > _RESUMABLE_THRESHOLD
        media = MediaIoBaseUpload(
            io.BytesIO(data),
            mimetype=mime_type,
            resumable=resumable,
            chunksize=_CHUNK_SIZE if resumable else -1,
        )
        request = self.service.files().update(
            fileId=file_id, media_body=media, fields="id", supportsAllDrives=True
        )
        try:
            updated = request.execute(http=self._http(), num_retries=_NUM_RETRIES)
        except Exception as e:
            self._log_failure(e, "updating file", file_id)
            _raise_if_refused(e, "updating file", file_id)
            raise
        logger.info("Updated Drive file %s (%d bytes)", updated["id"], len(data))
        return str(updated["id"])

    def _log_failure(self, error: Exception, action: str, target: str) -> None:
        if isinstance(error, RefreshError):
            logger.error(
                "Drive refresh token rejected while %s %s: it was revoked, expired (OAuth consent "
                "screen left in Testing), or belongs to another OAuth client. Get a new one with "
                "scripts/drive_oauth_consent.py: %s",
                action,
                target,
                error,
            )
        elif isinstance(error, HttpError):
            logger.error(
                "Drive error %s while %s %s: %s", error.status_code, action, target, error.reason, exc_info=True
            )
        else:
            logger.error("Unexpected error while %s %s: %s", action, target, error, exc_info=True)


def _raise_if_refused(
    error: Exception, action: str, target: str, statuses: tuple[int, ...] = (403, 404)
) -> None:
    """Raise `DriveFileError` from `error` when it is a refusal (status in `statuses`, no rate limit)."""
    if not isinstance(error, HttpError) or error.status_code not in statuses:
        return
    if error.status_code == 403 and _reasons(error) & _RATE_LIMIT_REASONS:
        return
    raise DriveFileError(
        f"Drive error {error.status_code} while {action} {target}", error.status_code
    ) from error


def _reasons(error: HttpError) -> set[str]:
    """The `reason` values of a Drive error body (`error.errors[].reason`)."""
    try:
        errors = json.loads(error.content.decode("utf-8"))["error"]["errors"]
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        return set()
    if not isinstance(errors, list):
        return set()
    return {str(item["reason"]) for item in errors if isinstance(item, dict) and "reason" in item}


def _quote(value: str) -> str:
    """Escape a value for a single-quoted string of a Drive search query."""
    return value.replace("\\", "\\\\").replace("'", "\\'")
