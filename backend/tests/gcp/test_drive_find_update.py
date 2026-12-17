"""Technical tests of DriveClient.find_files / can_edit / update / upload refusals, against FakeDrive."""

import json

import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response

from app.gcp import DriveClient, DriveFileError
from app.gcp.drive import _raise_if_refused
from tests.fakes import FakeDrive

NAME = "track_prospection.csv"


def client(*, folder: str | None = None, is_async: bool = False) -> DriveClient:
    return DriveClient("id", "secret", "token", default_folder_id=folder, is_async=is_async)


def test_find_files_returns_every_match_oldest_first_in_the_default_folder(drive: FakeDrive) -> None:
    newer = drive.add_file(NAME, b"b", folder="f", created_time="2026-03-01T00:00:00Z")
    older = drive.add_file(NAME, b"a", folder="f", created_time="2026-02-01T00:00:00Z")
    drive.add_file(NAME, b"c", folder="f", created_time="2026-01-01T00:00:00Z", trashed=True)
    drive.add_file(NAME, b"d", folder="other", created_time="2026-01-01T00:00:00Z")
    drive.add_file("other.csv", b"e", folder="f", created_time="2026-01-01T00:00:00Z")

    assert client(folder="f").find_files(NAME) == [older, newer]


def test_find_files_searches_the_given_folder_then_the_root(drive: FakeDrive) -> None:
    at_root = drive.add_file(NAME, b"a", created_time="2026-02-01T00:00:00Z")
    elsewhere = drive.add_file(NAME, b"b", folder="x", created_time="2026-02-01T00:00:00Z")

    assert client().find_files(NAME) == [at_root]
    assert client(folder="f").find_files(NAME, folder_id="x") == [elsewhere]
    assert client(folder="f").find_files(NAME) == []


def test_find_files_escapes_quotes_in_the_name(drive: FakeDrive) -> None:
    name = "l'équipe \\ 2.csv"
    file_id = drive.add_file(name, b"a", created_time="2026-02-01T00:00:00Z")
    drive.add_file("l", b"b", created_time="2026-02-01T00:00:00Z")

    assert client().find_files(name) == [file_id]


async def test_async_find_and_update(drive: FakeDrive) -> None:
    file_id = drive.add_file(NAME, b"old", folder="f", created_time="2026-02-01T00:00:00Z")
    async_drive = client(folder="f", is_async=True)

    assert await async_drive.find_files(NAME) == [file_id]
    assert await async_drive.find_files("missing.csv") == []
    assert await async_drive.can_edit(file_id) is True
    assert await async_drive.update(file_id, b"new", mime_type="text/csv") == file_id
    assert drive.files[file_id] == b"new"


def test_update_replaces_the_content_and_keeps_the_id(drive: FakeDrive) -> None:
    file_id = drive.add_file(NAME, b"old", folder="f", created_time="2026-02-01T00:00:00Z")

    assert client().update(file_id, b"new", "text/csv") == file_id
    assert drive.files[file_id] == b"new"
    assert drive.named(NAME) == [file_id]


def test_update_of_an_unknown_file_raises_drive_file_error(drive: FakeDrive) -> None:
    with pytest.raises(DriveFileError, match="404"):
        client().update("missing", b"new", "text/csv")


def test_can_edit_reads_the_capability(drive: FakeDrive) -> None:
    editable = drive.add_file(NAME, b"a", created_time="2026-02-01T00:00:00Z")
    read_only = drive.add_file(NAME, b"b", created_time="2026-02-01T00:00:00Z")
    drive.read_only.add(read_only)

    assert client().can_edit(editable) is True
    assert client().can_edit(read_only) is False
    with pytest.raises(DriveFileError, match="404") as raised:
        client().can_edit("missing")
    assert raised.value.status_code == 404


def test_update_of_a_read_only_file_raises_drive_file_error_403(drive: FakeDrive) -> None:
    file_id = drive.add_file(NAME, b"old", created_time="2026-02-01T00:00:00Z")
    drive.read_only.add(file_id)

    with pytest.raises(DriveFileError) as raised:
        client().update(file_id, b"new", "text/csv")
    assert raised.value.status_code == 403
    assert drive.files[file_id] == b"old"


def test_upload_and_update_with_storage_full_raise_drive_file_error_403(drive: FakeDrive) -> None:
    file_id = drive.add_file(NAME, b"old", created_time="2026-02-01T00:00:00Z")
    drive.quota_exceeded = True

    with pytest.raises(DriveFileError) as created:
        client(folder="f").upload(b"x", NAME, mime_type="text/csv")
    with pytest.raises(DriveFileError) as updated:
        client().update(file_id, b"new", "text/csv")
    assert created.value.status_code == updated.value.status_code == 403
    assert drive.named(NAME) == [file_id]


def _http_error(status: int, reason: str) -> HttpError:
    body = {"error": {"code": status, "message": "m", "errors": [{"reason": reason}]}}
    return HttpError(Response({"status": str(status)}), json.dumps(body).encode())


@pytest.mark.parametrize("reason", ["rateLimitExceeded", "userRateLimitExceeded"])
def test_a_403_rate_limit_is_not_a_refusal(reason: str) -> None:
    _raise_if_refused(_http_error(403, reason), "updating file", "id")  # does not raise


def test_a_404_on_upload_is_not_a_refusal() -> None:
    _raise_if_refused(_http_error(404, "notFound"), "uploading to folder", "f", statuses=(403,))


def test_invalid_arguments_raise_value_error() -> None:
    with pytest.raises(ValueError):
        client().find_files("")
    with pytest.raises(ValueError):
        client().find_files(NAME, folder_id="")
    with pytest.raises(ValueError):
        client().can_edit("")
    with pytest.raises(ValueError):
        client().update("", b"x")
    with pytest.raises(ValueError):
        client().update("id", "text")  # type: ignore[arg-type]
