"""Technical tests: the track file write when the prospect_leads batch stops early."""

import logging
from typing import Any

import pytest

from app.async_jobs import prospect_leads as module
from app.async_jobs.track_file import track_row
from app.gcp import DriveFileError
from app.globals.enum import JobType
from app.globals.job_message import JobMessage

ADDRESS = "secret.lead@example.tn"


class RecordingDrive:
    """Records the track file writes; `status`: every write fails with that Drive status."""

    def __init__(self, status: int | None = None) -> None:
        self.status = status
        self.writes: list[tuple[str | None, bytes]] = []

    async def update(self, file_id: str, data: bytes, mime_type: str) -> str:
        return self._write(file_id, data)

    async def upload(self, data: bytes, name: str, **kwargs: Any) -> str:
        return self._write(None, data)

    def _write(self, file_id: str | None, data: bytes) -> str:
        if self.status is not None:
            raise DriveFileError(f"Drive error {self.status}", self.status)
        self.writes.append((file_id, data))
        return file_id or "new-track"


def _job() -> JobMessage:
    return JobMessage(job_type=JobType.PROSPECT_LEADS, payload={"file_id": "f-1"})


def _rows() -> list[dict[str, str]]:
    return [track_row({"email": ADDRESS, "denomination": "Company"}, sent=True)]


@pytest.mark.parametrize("status", [503, 403])
async def test_a_failed_early_stop_write_is_logged_without_address(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    monkeypatch.setattr(module, "get_async_drive_client", lambda: RecordingDrive(status))

    with caplog.at_level(logging.ERROR):
        await module._write_track_on_stop(_job(), "track-1", _rows())  # does not raise

    assert "Track file not written on early stop" in caplog.text
    assert ADDRESS not in caplog.text
