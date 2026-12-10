"""Technical tests of the prospect_leads lease: release failure, and the re-read of raw_leads before
writing `failed`."""

import logging
from typing import Any

import pytest

from app.async_jobs import prospect_leads as module
from app.gcp import FirestoreClient
from app.globals.enum import JobType, Status
from app.globals.job_message import JobMessage
from tests.fakes import FakeDrive, FakeFirestore

FILE_ID = "f-1"
ADDRESS = "secret.lead@example.tn"
LEASE = "leases/prospection"


def _job() -> JobMessage:
    return JobMessage(job_type=JobType.PROSPECT_LEADS, payload={"file_id": FILE_ID})


def _store_running_file(fake_db: FakeFirestore) -> None:
    fake_db.documents[f"raw_leads/{FILE_ID}"] = {
        "file_id": FILE_ID, "index": 1, "status": "running",
        "created_at": "2026-12-01T09:00:00Z", "updated_at": "2026-12-01T09:00:00Z",
    }


async def test_a_failed_release_is_logged_and_the_answer_is_kept(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    fake_db: FakeFirestore, drive: FakeDrive,
) -> None:
    _store_running_file(fake_db)
    drive.files[FILE_ID] = f"denomination,email\nAlpha,{ADDRESS}\n".encode()

    def release_down(self: FirestoreClient, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"Firestore down for {ADDRESS}")

    monkeypatch.setattr(FirestoreClient, "release_lease", release_down)

    with caplog.at_level(logging.ERROR):
        response = await module.prospect_leads(_job())

    assert response is not None and response.status == Status.SUCCESS
    assert response.data == {"file_id": FILE_ID, "sent": 1, "not_sent": 0}
    assert "Lease not released" in caplog.text
    assert ADDRESS not in caplog.text
    assert fake_db.get(LEASE) is not None  # left to expire


async def test_failed_is_not_written_over_a_file_no_longer_running(
    fake_db: FakeFirestore, drive: FakeDrive,
) -> None:
    """The file stops (unknown on Drive), but meanwhile its status changed: it is kept."""
    _store_running_file(fake_db)
    answer = drive.answer

    def complete_then_answer(file_id: str) -> Any:
        fake_db.documents[f"raw_leads/{FILE_ID}"]["status"] = "completed"
        return answer(file_id)

    drive.answer = complete_then_answer  # type: ignore[method-assign]

    response = await module.prospect_leads(_job())

    assert response is not None and response.status == Status.FAILED
    assert fake_db.get(f"raw_leads/{FILE_ID}")["status"] == "completed"
    assert fake_db.get(LEASE) is None


async def test_failed_is_written_over_a_file_still_running(
    fake_db: FakeFirestore, drive: FakeDrive,
) -> None:
    _store_running_file(fake_db)

    response = await module.prospect_leads(_job())

    assert response is not None and response.status == Status.FAILED
    assert fake_db.get(f"raw_leads/{FILE_ID}")["status"] == "failed"
    assert fake_db.get(LEASE) is None


async def test_a_busy_lease_gives_up_at_info_not_as_an_error(
    caplog: pytest.LogCaptureFixture, fake_db: FakeFirestore,
) -> None:
    _store_running_file(fake_db)
    fake_db.documents[LEASE] = {
        "holder": "other-job", "expires_at": "2026-12-09T09:10:00Z",
        "created_at": "2026-12-09T08:45:00Z", "updated_at": "2026-12-09T08:45:00Z",
    }
    job = _job()

    with caplog.at_level(logging.INFO, logger=module.__name__):
        response = await module.prospect_leads(job)

    assert response is None  # exhausted: the worker route answers 503
    giveups = [r for r in caplog.records if "Lease busy, the message will be redelivered" in r.message]
    assert [r.levelno for r in giveups] == [logging.INFO]
    assert (giveups[0].job_id, giveups[0].job_type) == (job.job_id, "prospect_leads")  # type: ignore[attr-defined]
    assert not hasattr(giveups[0], "error_type")
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_other_giveups_stay_errors(
    caplog: pytest.LogCaptureFixture, fake_db: FakeFirestore, drive: FakeDrive,
) -> None:
    _store_running_file(fake_db)
    drive.down = True

    with caplog.at_level(logging.INFO, logger=module.__name__):
        response = await module.prospect_leads(_job())

    assert response is None
    errors = [r for r in caplog.records if r.message == "Job attempts exhausted"]
    assert [r.levelno for r in errors] == [logging.ERROR]
    assert "Lease busy" not in caplog.text
