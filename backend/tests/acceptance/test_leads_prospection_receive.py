"""
leads-prospection, slice 2a: a launched file reaches the worker, which reads its CSV on Drive.

Covers app/routers/handler, app/async_jobs/prospect_leads and the download errors of app/gcp/drive.
Not covered (C items): missing or damaged raw_leads document, unknown job type, files over 10 MB,
CSV edited during the job, outage longer than every redelivery, access control of the routes.
"""

import base64
import json
from typing import Any

import httpx
import pytest

from tests.fakes import FakeDrive, FakeFirestore, PublishSpy

FILE_ID = "1AbC_drive-file"
DOCUMENT = f"raw_leads/{FILE_ID}"
PAST = "2026-01-05T09:00:00Z"

TWO_LEADS = """\
denomination,ident,activite,telephone,gouvernorat,responsable,email,telephone_detail,url
Société Alpha,1,Conseil,70000001,Tunis,Responsable A,contact@alpha.example.com,,https://alpha.example.com
Beta,2,"Conseil, audit",70000002,Sfax,Responsable B,contact@beta.example.com,,https://beta.example.com
"""
NO_DENOMINATION = """\
ident,email
1,contact@alpha.example.com
"""
NO_EMAIL = """\
ident,denomination
1,Alpha
"""
THREE_LEADS_MARKED_SENT = """\
email,denomination,sent,unknown_column
contact@alpha.example.com,Alpha,yes,x
contact@beta.example.com,Beta,yes,y
contact@gamma.example.com,Gamma,yes,z
"""

type Job = dict[str, Any]


@pytest.fixture
async def job(client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy) -> Job:
    """The message published by a launch made in the past; the file is running."""
    await client.post("/leads/prospection", json={"file_id": FILE_ID})
    fake_db.documents[DOCUMENT].update(created_at=PAST, updated_at=PAST)
    [message] = publish_spy.messages
    return message


async def push(client: httpx.AsyncClient, data: str) -> httpx.Response:
    """Send the envelope of a Pub/Sub push, whose `data` is base64."""
    message = {"data": data, "messageId": "1", "publishTime": PAST, "attributes": {}}
    envelope = {"message": message, "subscription": "projects/test-project/subscriptions/jobs"}
    return await client.post("/pubsub_job", json=envelope)


async def deliver(client: httpx.AsyncClient, job: Job) -> httpx.Response:
    """Deliver the published message as Pub/Sub does."""
    return await push(client, base64.b64encode(json.dumps(job).encode()).decode())


async def test_published_message_is_received_and_leads_are_counted(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore
) -> None:
    """The message published by the launch makes the worker read the CSV and count its leads."""
    # Excel exports start with a UTF-8 BOM, here right before `denomination`, a required column.
    drive.files[FILE_ID] = b"\xef\xbb\xbf" + TWO_LEADS.encode()

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json() == {
        "status": "success",
        "data": {"file_id": FILE_ID, "sent": 2, "not_sent": 0},
    }
    assert fake_db.get(DOCUMENT)["status"] == "completed"


async def test_message_from_cloud_tasks_gets_the_same_answer(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive
) -> None:
    """The same message delivered by Cloud Tasks gets the same answer."""
    drive.files[FILE_ID] = TWO_LEADS.encode()

    response = await client.post("/cloud_task", json=job)

    assert response.status_code == 200
    assert response.json() == {
        "status": "success",
        "data": {"file_id": FILE_ID, "sent": 2, "not_sent": 0},
    }


async def test_redelivered_message_reads_the_file_once(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive
) -> None:
    """A message delivered twice is answered as a success twice, but the job runs once."""
    drive.files[FILE_ID] = TWO_LEADS.encode()

    first = await deliver(client, job)
    second = await deliver(client, job)

    assert (first.status_code, second.status_code) == (200, 200)
    assert (first.json()["status"], second.json()["status"]) == ("success", "success")
    assert drive.downloads == 1


async def test_unreadable_message_is_refused(client: httpx.AsyncClient, drive: FakeDrive) -> None:
    """A message that cannot be decoded is refused for good, and nothing is read."""
    response = await push(client, data="not-base64")

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["error"]["type"]) == ("failed", "InvalidJobMessage")
    assert drive.downloads == 0


async def test_unknown_file_is_marked_failed_without_retry(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore
) -> None:
    """A file unknown on Drive is marked failed at once, so that it can be launched again."""
    before = fake_db.get(DOCUMENT)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    after = fake_db.get(DOCUMENT)
    assert after == {**before, "status": "failed", "updated_at": after["updated_at"]}
    assert after["updated_at"] > PAST
    assert drive.downloads == 1


async def test_google_sheet_is_marked_failed(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore
) -> None:
    """A Google Sheet is not a CSV file: it is refused and the file is marked failed."""
    drive.google_sheets.add(FILE_ID)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert fake_db.get(DOCUMENT)["status"] == "failed"


async def test_missing_rights_mark_the_file_failed_without_retry(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore
) -> None:
    """A file we have no right to read is marked failed at once, and the job does not retry."""
    drive.no_rights.add(FILE_ID)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert fake_db.get(DOCUMENT)["status"] == "failed"
    assert drive.downloads == 1


async def test_missing_required_column_marks_the_file_failed(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore
) -> None:
    """A CSV without the company name is refused and the file is marked failed."""
    drive.files[FILE_ID] = NO_DENOMINATION.encode()

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert fake_db.get(DOCUMENT)["status"] == "failed"


async def test_missing_email_column_marks_the_file_failed(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore
) -> None:
    """A CSV without the email column is refused and the file is marked failed."""
    drive.files[FILE_ID] = NO_EMAIL.encode()

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert fake_db.get(DOCUMENT)["status"] == "failed"


async def test_optional_and_unexpected_columns_do_not_change_the_count(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore
) -> None:
    """Only email and company name are needed; other columns, `sent` included, are ignored."""
    drive.files[FILE_ID] = THREE_LEADS_MARKED_SENT.encode()

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 3, "not_sent": 0}
    assert fake_db.get(DOCUMENT)["status"] == "completed"


async def test_drive_outage_returns_503_after_three_attempts(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore
) -> None:
    """During a Drive outage the job is tried 3 times, then left to be delivered again later."""
    drive.down = True

    response = await deliver(client, job)

    assert response.status_code == 503
    body = response.json()
    assert (body["status"], body["error"]["type"]) == ("failed", "RetryExhausted")
    assert drive.downloads == 3
    assert fake_db.get(DOCUMENT)["status"] == "running"


async def test_message_for_a_file_not_running_is_ignored(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore
) -> None:
    """A message for a file that is no longer running is answered as a success and ignored."""
    fake_db.documents[DOCUMENT]["status"] = "failed"
    drive.files[FILE_ID] = TWO_LEADS.encode()
    before = fake_db.get(DOCUMENT)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert drive.downloads == 0
    assert fake_db.get(DOCUMENT) == before
