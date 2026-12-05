"""
Google Drive wrapper usable in synchronous or asynchronous mode, acting as one Google user.

    drive = DriveClient(client_id, client_secret, refresh_token, default_folder_id="1AbC...")
    async_drive = DriveClient(..., is_async=True)

    file_id = drive.upload(pdf_bytes, "proposal.pdf", mime_type="application/pdf")
    content = await async_drive.download(file_id)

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

Retries: transient Drive errors (429, 5xx) are retried a few times inside a
call. Duplicate protection is the caller's job: calling `upload` twice creates
two files.
"""

import asyncio
import io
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


class DriveFileError(Exception):
    """
    A file cannot be downloaded: unknown or not visible (404), or refused (any
    403: missing rights, quota, Google Docs or Sheets file).

    The message holds the status code and the file ID only. The Drive error is
    the `__cause__`.
    """


class DriveClient:
    """
    Thin wrapper around the Drive v3 API for uploading and downloading files.

    With `is_async=False` (the default), `upload` and `download` block until
    Drive answers: use them from plain `def` code. With `is_async=True`, they
    return awaitables and run the SDK (which is blocking) in a worker thread:
    use them from `async def` code. Both modes apply the same validation and
    raise the same errors.

    The Drive service object is created lazily on first use and can be
    injected, so importing or instantiating this class never contacts Google
    and tests can pass a fake service. Each call gets its own HTTP connection,
    because the SDK's transport is not thread-safe.

    Errors are logged, then raised: `DriveFileError` for a download answered
    404 (the file doesn't exist or isn't visible to the user) or 403 (missing
    permission, quota, or a Google Docs file, which has no binary content to
    download), and unchanged otherwise: `HttpError` for any other Drive error,
    `RefreshError` if Google rejects the refresh token.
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
            HttpError: If Drive refuses the upload (e.g. 404 unknown folder)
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
            if isinstance(e, HttpError) and e.status_code in (403, 404):
                raise DriveFileError(f"Drive error {e.status_code} while downloading file {file_id}") from e
            raise
        content = buffer.getvalue()
        logger.info("Downloaded Drive file %s (%d bytes)", file_id, len(content))
        return content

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
