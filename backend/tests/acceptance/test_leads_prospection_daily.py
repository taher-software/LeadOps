"""
leads-prospection, slice 4a: a launched file is emailed 50 rows per working day until its end,
each batch scheduling the next one through Cloud Tasks.

Covers app/async_jobs/prospect_leads (daily cap read from and written to `raw_leads`; successor
enqueued at the end of a batch that leaves rows, and also when the cap is already reached;
enqueue failure answered 503), app/globals/raw_leads (`batch_date`, `rows_today`) and
app/core/clock (`now()`, the only clock of the job), through the worker routes POST /pubsub_job
and POST /cloud_task (a task delivered the next day).

Fakes: Drive, Resend and Cloud Tasks below their SDK (tests/fakes.py, fixture `cloud_tasks` of
tests/conftest.py; the real wrapper app/gcp/cloud_tasks names a task after a sha256 of
its id, and treats an id already taken as "already enqueued"); "now" set with the local fixture
`now`, which replaces `app.core.clock.now` wherever the app imported it. Tunis is UTC+1.
"No email" is asserted on the requests made to Resend (`requested`), never on what Resend really
delivered.

Documents written by slices 1 to 3 (no `batch_date`, no `rows_today`) are the starting point of
every test that launches a file or sets its index by hand (tests 1, 3, 7): they must still work.

Not covered here (slice 4b): the lease, the relaunch of a file without progress for 4 days,
`failed` never overwriting a relaunched file. Not covered (C items): a message dropped by Pub/Sub
after 7 days of failed enqueues, Tunisian holidays, a task deleted by hand, a lease held past
15 min. Not covered: the number of attempts made on Cloud Tasks before the 503 (only the 503).

Already green before 4a, kept as a guard: test 3 (a completed file enqueues nothing).
"""

import base64
import csv
import hashlib
import importlib
import io
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from tests.fakes import FakeCloudTasks, FakeDrive, FakeFirestore, FakeResend, PublishSpy

FILE_ID = "1AbC_drive-file"
DOCUMENT = f"raw_leads/{FILE_ID}"
PAST = "2026-01-05T09:00:00Z"
TUNIS = timezone(timedelta(hours=1))
WEDNESDAY_10AM = datetime(2026, 12, 9, 10, 0, tzinfo=TUNIS)

type Job = dict[str, Any]


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], None]:
    """Set the moment the job reads from `app.core.clock.now()`.

    Until app/core/clock.py exists nothing is replaced: the job runs on the real clock and the
    tests fail on their assertions (no task, no `batch_date`), not here.
    """

    def set_now(moment: datetime) -> None:
        try:
            clock = importlib.import_module("app.core.clock")
        except ModuleNotFoundError:
            return
        current = clock.now
        fixed = moment.astimezone(UTC)

        def fixed_now() -> datetime:
            return fixed

        for module in [m for name, m in list(sys.modules.items()) if name.split(".")[0] == "app"]:
            if getattr(module, "now", None) is current:
                monkeypatch.setattr(module, "now", fixed_now)

    return set_now


def leads_csv(count: int) -> bytes:
    """A leads file of `count` rows; row n is lead n, lead{n:03d}@example.tn."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["denomination", "email"])
    writer.writerows([f"Company {n}", f"lead{n:03d}@example.tn"] for n in range(1, count + 1))
    return out.getvalue().encode()


def leads(first: int, last: int) -> list[str]:
    """Addresses of the rows first to last."""
    return [f"lead{n:03d}@example.tn" for n in range(first, last + 1)]


def requested(resend_api: FakeResend, since: int = 0) -> list[str]:
    """Addresses of the email requests made to Resend; `since`: skip the earlier requests."""
    return [call["to"] for call in resend_api.calls[since:]]


def named(task_id: str) -> str:
    """Last part of the name Cloud Tasks gives the task of this id (app/gcp/cloud_tasks)."""
    return hashlib.sha256(task_id.encode()).hexdigest()


def queued(cloud_tasks: FakeCloudTasks) -> dict[str, dict[str, Any]]:
    """The tasks in the queue, keyed by the last part of their name."""
    return {name.rsplit("/", 1)[-1]: task for name, task in cloud_tasks.tasks.items()}


def progress(fake_db: FakeFirestore) -> tuple[Any, ...]:
    """Where the file stands: (status, index, batch_date, rows_today)."""
    doc = fake_db.get(DOCUMENT) or {}
    return doc.get("status"), doc.get("index"), doc.get("batch_date"), doc.get("rows_today")


@pytest.fixture
async def job(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy,
    now: Callable[[datetime], None],
) -> Job:
    """The message published by a launch made on Wednesday 2026-12-09 at 10:00 in Tunis; the
    file is running at row 1 and its document has no `batch_date` nor `rows_today` yet.
    """
    now(WEDNESDAY_10AM)
    await client.post("/leads/prospection", json={"file_id": FILE_ID})
    fake_db.documents[DOCUMENT].update(created_at=PAST, updated_at=PAST)
    [message] = publish_spy.messages
    return message


async def deliver(client: httpx.AsyncClient, job: Job) -> httpx.Response:
    """Deliver the published message as a Pub/Sub push does."""
    data = base64.b64encode(json.dumps(job).encode()).decode()
    message = {"data": data, "messageId": "1", "publishTime": PAST, "attributes": {}}
    envelope = {"message": message, "subscription": "projects/test-project/subscriptions/jobs"}
    return await client.post("/pubsub_job", json=envelope)


async def test_batch_leaving_rows_schedules_the_next_batch_tomorrow_at_9(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    cloud_tasks: FakeCloudTasks,
) -> None:
    """On Wednesday at 10:00, a file of 120 rows gets its first 50 emails, and one task is
    enqueued for Thursday 09:00 in Tunis: a new prospect_leads job for the same file, posted to
    /cloud_task. The file records 50 rows sent on 2026-12-09.
    """
    drive.files[FILE_ID] = leads_csv(120)

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 50, "not_sent": 0}
    assert progress(fake_db) == ("running", 51, "2026-12-09", 50)
    tasks = queued(cloud_tasks)
    assert list(tasks) == [named(f"prospect-{FILE_ID}-2026-12-10")]
    [task] = tasks.values()
    assert task["schedule_time"] == datetime(2026, 12, 10, 8, 0, tzinfo=UTC)  # 09:00 in Tunis
    assert task["url"] == "https://leadops.example.run.app/cloud_task"
    assert task["body"]["job_type"] == "prospect_leads"
    assert task["body"]["payload"] == {"file_id": FILE_ID}
    assert task["body"]["job_id"] != job["job_id"]


async def test_friday_batch_schedules_the_next_batch_on_monday(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, cloud_tasks: FakeCloudTasks,
    now: Callable[[datetime], None],
) -> None:
    """A batch run on Friday 2026-12-11 schedules the next one on Monday 2026-12-14 at 09:00 in
    Tunis, not on Saturday.
    """
    drive.files[FILE_ID] = leads_csv(120)
    now(datetime(2026, 12, 11, 10, 0, tzinfo=TUNIS))

    await deliver(client, job)

    tasks = queued(cloud_tasks)
    assert list(tasks) == [named(f"prospect-{FILE_ID}-2026-12-14")]
    assert tasks[named(f"prospect-{FILE_ID}-2026-12-14")]["schedule_time"] == datetime(
        2026, 12, 14, 8, 0, tzinfo=UTC
    )


async def test_last_rows_complete_the_file_and_schedule_nothing(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    cloud_tasks: FakeCloudTasks, resend_api: FakeResend,
) -> None:
    """A file of 60 rows already at row 51: rows 51 to 60 are emailed, the file is completed,
    and no task is enqueued. [already green: guard, no task for a completed file]
    """
    drive.files[FILE_ID] = leads_csv(60)
    fake_db.documents[DOCUMENT]["index"] = 51

    await deliver(client, job)

    assert requested(resend_api) == leads(51, 60)
    assert progress(fake_db)[:2] == ("completed", 61)
    assert cloud_tasks.requests == []


async def test_cap_reached_sends_nothing_and_leaves_one_task_in_the_queue(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    cloud_tasks: FakeCloudTasks, resend_api: FakeResend,
) -> None:
    """The message is redelivered the same day after its completion marker was lost: the 50 rows
    of the day are already sent, so nothing is emailed or written, the answer counts 0 and 0, the
    marker is stored, and the job asks again for the same task: the queue still holds one task.
    """
    drive.files[FILE_ID] = leads_csv(120)
    await deliver(client, job)
    del fake_db.documents[f"job_runs/{job['job_id']}"]
    before, after_first_batch = len(resend_api.calls), fake_db.get(DOCUMENT)

    response = await deliver(client, job)

    assert response.json() == {
        "status": "success", "data": {"file_id": FILE_ID, "sent": 0, "not_sent": 0},
    }
    assert requested(resend_api, since=before) == []
    assert fake_db.get(DOCUMENT) == after_first_batch
    assert fake_db.get(f"job_runs/{job['job_id']}") is not None
    tomorrow = named(f"prospect-{FILE_ID}-2026-12-10")
    assert [name.rsplit("/", 1)[-1] for name in cloud_tasks.requests] == [tomorrow, tomorrow]
    assert list(queued(cloud_tasks)) == [tomorrow]


async def test_cap_partly_used_today_limits_the_batch_to_the_rest(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    resend_api: FakeResend,
) -> None:
    """30 rows of the file were already processed today: this batch takes only 20 rows (51 to
    70), and the file records 50 rows today.
    """
    drive.files[FILE_ID] = leads_csv(120)
    fake_db.documents[DOCUMENT].update(index=51, batch_date="2026-12-09", rows_today=30)

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 20, "not_sent": 0}
    assert requested(resend_api) == leads(51, 70)
    assert progress(fake_db) == ("running", 71, "2026-12-09", 50)


async def test_new_day_in_tunis_gives_a_full_batch_again(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    resend_api: FakeResend, now: Callable[[datetime], None],
) -> None:
    """The 50 rows of Tuesday 2026-12-08 were sent; at 00:30 on Wednesday in Tunis (still
    Tuesday in UTC) it is a new day: 50 rows are sent and the counter restarts on 2026-12-09.
    """
    drive.files[FILE_ID] = leads_csv(120)
    fake_db.documents[DOCUMENT].update(index=51, batch_date="2026-12-08", rows_today=50)
    now(datetime(2026, 12, 9, 0, 30, tzinfo=TUNIS))

    await deliver(client, job)

    assert requested(resend_api) == leads(51, 100)
    assert progress(fake_db) == ("running", 101, "2026-12-09", 50)


async def test_enqueue_failure_answers_503_and_redelivery_enqueues_without_sending(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    cloud_tasks: FakeCloudTasks, resend_api: FakeResend,
) -> None:
    """Cloud Tasks is down at the end of the batch: 503 after the attempts, each lead emailed
    once. Once Cloud Tasks is back, the redelivered message emails no one, enqueues the task for
    tomorrow, stores its marker and answers 0 and 0.
    """
    drive.files[FILE_ID] = leads_csv(120)
    cloud_tasks.down = True

    outage = await deliver(client, job)

    assert outage.status_code == 503
    assert requested(resend_api) == leads(1, 50)
    assert queued(cloud_tasks) == {}

    cloud_tasks.down = False
    before = len(resend_api.calls)

    redelivered = await deliver(client, job)

    assert redelivered.json() == {
        "status": "success", "data": {"file_id": FILE_ID, "sent": 0, "not_sent": 0},
    }
    assert requested(resend_api, since=before) == []
    assert list(queued(cloud_tasks)) == [named(f"prospect-{FILE_ID}-2026-12-10")]
    assert fake_db.get(f"job_runs/{job['job_id']}") is not None


async def test_task_delivered_next_morning_sends_the_next_fifty_rows(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    cloud_tasks: FakeCloudTasks, resend_api: FakeResend, now: Callable[[datetime], None],
) -> None:
    """The chain end to end: Wednesday's batch enqueues a task; delivered by Cloud Tasks on
    Thursday at 09:00, it emails rows 51 to 100 and enqueues Friday's task.
    """
    drive.files[FILE_ID] = leads_csv(120)
    await deliver(client, job)
    tasks = list(queued(cloud_tasks).values())
    assert len(tasks) == 1, "Wednesday's batch enqueued no task"
    thursday_task = tasks[0]
    now(datetime(2026, 12, 10, 9, 0, tzinfo=TUNIS))
    before = len(resend_api.calls)

    response = await client.post("/cloud_task", json=thursday_task["body"])

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 50, "not_sent": 0}
    assert requested(resend_api, since=before) == leads(51, 100)
    assert progress(fake_db) == ("running", 101, "2026-12-10", 50)
    assert named(f"prospect-{FILE_ID}-2026-12-11") in queued(cloud_tasks)


async def test_weekend_delivery_sends_nothing_and_schedules_monday(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    cloud_tasks: FakeCloudTasks, resend_api: FakeResend, now: Callable[[datetime], None],
) -> None:
    """A message delivered on Saturday 2026-12-12 at 00:10 in Tunis, after Friday's batch of 50:
    no email, nothing written to raw_leads, answer 0 and 0, marker stored, and one task for
    Monday 2026-12-14 at 09:00 in Tunis. [gate.code 4a, D1 option 2]
    """
    drive.files[FILE_ID] = leads_csv(120)
    fake_db.documents[DOCUMENT].update(index=51, batch_date="2026-12-11", rows_today=50)
    before = fake_db.get(DOCUMENT)
    now(datetime(2026, 12, 12, 0, 10, tzinfo=TUNIS))

    response = await deliver(client, job)

    assert response.json() == {
        "status": "success", "data": {"file_id": FILE_ID, "sent": 0, "not_sent": 0},
    }
    assert requested(resend_api) == []
    assert fake_db.get(DOCUMENT) == before
    assert fake_db.get(f"job_runs/{job['job_id']}") is not None
    monday = named(f"prospect-{FILE_ID}-2026-12-14")
    assert list(queued(cloud_tasks)) == [monday]
    assert queued(cloud_tasks)[monday]["schedule_time"] == datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
