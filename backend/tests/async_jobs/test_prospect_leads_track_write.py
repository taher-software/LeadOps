"""Technical tests: how prospect_leads classifies a Drive refusal of the final track file write."""

from typing import Any

import pytest

from app.async_jobs import prospect_leads as module
from app.async_jobs.track_file import TrackFileNotWritable
from app.gcp import DriveFileError


class RefusingDrive:
    """Answers every write with a DriveFileError of the given status."""

    def __init__(self, status: int) -> None:
        self.status = status

    async def update(self, *args: Any, **kwargs: Any) -> str:
        raise DriveFileError(f"Drive error {self.status}", self.status)

    async def upload(self, *args: Any, **kwargs: Any) -> str:
        raise DriveFileError(f"Drive error {self.status}", self.status)


@pytest.mark.parametrize("track_id", ["track-1", None], ids=["update", "create"])
async def test_a_403_on_write_is_functional(
    monkeypatch: pytest.MonkeyPatch, track_id: str | None
) -> None:
    monkeypatch.setattr(module, "get_async_drive_client", lambda: RefusingDrive(403))

    with pytest.raises(TrackFileNotWritable) as raised:
        await module._write_track(track_id, [])
    assert raised.value.__cause__ is None


async def test_a_404_on_update_stays_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "get_async_drive_client", lambda: RefusingDrive(404))

    with pytest.raises(DriveFileError):
        await module._write_track("track-1", [])
