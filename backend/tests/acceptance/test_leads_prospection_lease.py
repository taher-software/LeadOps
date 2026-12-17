"""
leads-prospection, slice 4b: two prospection jobs never run at the same moment, and a running file
without progress for 4 days can be launched again.

Covers app/async_jobs/prospect_leads (the lease `leases/prospection {holder, expires_at, ...}`
taken before the completion marker is read, answered 503 while another job holds it, taken over
once expired, released at the end whatever the outcome), the lease methods of app/gcp/firestore
(a Firestore transaction), app/globals/lease, through the worker route POST /pubsub_job; and the
relaunch rule of app/routers/leads (running, `updated_at` older than 4 days), through
POST /leads/prospection.

Fakes: Drive and Resend below their SDK; Firestore below its SDK, transactions included
(tests/fakes.py: the SDK's own `transactional` decorators drive the fake transaction, and a
commit over a document changed meanwhile is answered `Aborted`, as Firestore does). The clock is
the conftest `fixed_clock`: Wednesday 2026-12-09 10:00 in Tunis, 09:00 UTC. While the job runs,
the lease is observed at each Drive download (`watch_lease`). "No email" is asserted on the
requests made to Resend, never on what Resend really delivered.

Not covered (C items): a lease held past its 15 min by a slow job (two jobs overlap), a failure
to release the lease (it expires after 15 min). Not covered: the duration setting
`PROSPECTION_LEASE_SECONDS`; the re-read of raw_leads before writing `failed` (no scenario in
the contract where the stale value differs: open question at gate.tests 4b).

Already green before 4b, kept as a guard: test 8 (a running file with recent progress gets 409).
"""

import asyncio
import base64
import json
from typing import Any

import httpx
import pytest

from tests.fakes import FakeDrive, FakeFirestore, FakeResend, PublishSpy

FILE_ID = "1AbC_drive-file"
OTHER_FILE_ID = "2XyZ_other-file"
LEASE = "leases/prospection"
PAST = "2026-01-05T09:00:00Z"
THREE_LEADS = b"denomination,email\nAlpha,lead1@example.tn\nBeta,lead2@example.tn\nGamma,lead3@example.tn\n"

type Job = dict[str, Any]


def document(file_id: str = FILE_ID) -> str:
    return f"raw_leads/{file_id}"


def lease(holder: str, expires_at: str) -> dict[str, Any]:
    """A lease document as the job stores it (dates as UTC ISO 8601 strings)."""
    return {
        "holder": holder, "expires_at": expires_at,
        "created_at": "2026-12-09T08:45:00Z", "updated_at": "2026-12-09T08:45:00Z",
    }


def watch_lease(drive: FakeDrive, fake_db: FakeFirestore) -> list[str | None]:
    """Holder of the lease at each Drive download made by the job (None: no lease)."""
    seen: list[str | None] = []
    answer = drive.answer

    def answer_and_look(file_id: str) -> Any:
        seen.append((fake_db.get(LEASE) or {}).get("holder"))
        return answer(file_id)

    drive.answer = answer_and_look  # type: ignore[method-assign]
    return seen


async def launch(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy, file_id: str
) -> Job:
    """Launch a file in the past and return the message published for it."""
    await client.post("/leads/prospection", json={"file_id": file_id})
    fake_db.documents[document(file_id)].update(created_at=PAST, updated_at=PAST)
    return publish_spy.messages[-1]


@pytest.fixture
async def job(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy, drive: FakeDrive
) -> Job:
    """The message of a launched file of 3 leads, not delivered yet."""
    drive.files[FILE_ID] = THREE_LEADS
    return await launch(client, fake_db, publish_spy, FILE_ID)


async def deliver(client: httpx.AsyncClient, job: Job) -> httpx.Response:
    """Deliver the published message as a Pub/Sub push does."""
    data = base64.b64encode(json.dumps(job).encode()).decode()
    message = {"data": data, "messageId": "1", "publishTime": PAST, "attributes": {}}
    envelope = {"message": message, "subscription": "projects/test-project/subscriptions/jobs"}
    return await client.post("/pubsub_job", json=envelope)


class TestLease:
    """POST /pubsub_job, job prospect_leads: one job at a time"""

    async def test_lease_held_by_another_job_answers_503_and_does_nothing(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
        resend_api: FakeResend,
    ) -> None:
        """Another job holds the lease until 10:10: the delivery is answered 503 (to be
        redelivered), nothing is downloaded or emailed, the file and its marker are untouched,
        and the lease still belongs to the other job.
        """
        fake_db.documents[LEASE] = lease("other-job", expires_at="2026-12-09T09:10:00Z")
        before = fake_db.get(document())

        response = await deliver(client, job)

        assert response.status_code == 503
        body = response.json()
        assert (body["status"], body["error"]["type"]) == ("failed", "RetryExhausted")
        assert drive.downloads == 0
        assert resend_api.calls == []
        assert fake_db.get(document()) == before
        assert fake_db.get(f"job_runs/{job['job_id']}") is None
        assert fake_db.get(LEASE) == lease("other-job", expires_at="2026-12-09T09:10:00Z")

    async def test_expired_lease_is_taken_over_and_released_at_the_end(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    ) -> None:
        """A job that crashed left a lease that expired at 09:59: the new job takes it over,
        emails its 3 leads holding the lease, and releases it at the end.
        """
        fake_db.documents[LEASE] = lease("crashed-job", expires_at="2026-12-09T08:59:00Z")
        seen = watch_lease(drive, fake_db)

        response = await deliver(client, job)

        assert response.json() == {
            "status": "success", "data": {"file_id": FILE_ID, "sent": 3, "not_sent": 0},
        }
        assert seen and set(seen) == {job["job_id"]}
        assert fake_db.get(LEASE) is None

    async def test_lease_released_after_a_batch_lets_the_next_file_run(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
        publish_spy: PublishSpy,
    ) -> None:
        """A batch holds the lease while it runs and frees it at the end; the job of a second
        file then runs normally.
        """
        seen = watch_lease(drive, fake_db)
        await deliver(client, job)
        first_batch = list(seen)
        drive.files[OTHER_FILE_ID] = b"denomination,email\nDelta,lead4@example.tn\n"
        other_job = await launch(client, fake_db, publish_spy, OTHER_FILE_ID)

        response = await deliver(client, other_job)

        assert first_batch and set(first_batch) == {job["job_id"]}
        assert response.json() == {
            "status": "success", "data": {"file_id": OTHER_FILE_ID, "sent": 1, "not_sent": 0},
        }
        assert fake_db.get(LEASE) is None

    async def test_lease_released_after_a_refused_file(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    ) -> None:
        """A file unknown on Drive is marked failed, and the lease the job held is released."""
        del drive.files[FILE_ID]
        seen = watch_lease(drive, fake_db)

        response = await deliver(client, job)

        assert (response.status_code, response.json()["status"]) == (200, "failed")
        assert fake_db.get(document())["status"] == "failed"
        assert seen and set(seen) == {job["job_id"]}
        assert fake_db.get(LEASE) is None

    async def test_lease_released_after_retries_are_exhausted(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    ) -> None:
        """Drive is down: the job answers 503 after its attempts, and the lease it held is
        released, so the redelivery (or another file) is not blocked for 15 minutes.
        """
        drive.down = True
        seen = watch_lease(drive, fake_db)

        response = await deliver(client, job)

        assert response.status_code == 503
        assert seen and set(seen) == {job["job_id"]}
        assert fake_db.get(LEASE) is None

    async def test_two_simultaneous_deliveries_email_each_lead_once(
        self, client: httpx.AsyncClient, job: Job, fake_db: FakeFirestore, resend_api: FakeResend,
    ) -> None:
        """Pub/Sub delivers the same message twice at the same moment: one delivery runs the
        batch, the other finds the lease busy (503) or the job already done (ignored); each
        lead gets one email request in total, and the file moves forward once.
        """
        first, second = await asyncio.gather(deliver(client, job), deliver(client, job))

        answers = sorted(
            [(r.status_code, r.json()["status"], r.json().get("data")) for r in (first, second)],
            key=lambda answer: answer[2] != {"file_id": FILE_ID, "sent": 3, "not_sent": 0},
        )
        assert answers[0] == (200, "success", {"file_id": FILE_ID, "sent": 3, "not_sent": 0})
        assert answers[1] in [(503, "failed", None), (200, "success", {"file_id": FILE_ID})]
        assert [call["to"] for call in resend_api.calls] == [
            "lead1@example.tn", "lead2@example.tn", "lead3@example.tn",
        ]
        stored = fake_db.get(document())
        assert (stored["status"], stored["index"], stored["rows_today"]) == ("completed", 4, 3)
        assert fake_db.get(f"job_runs/{job['job_id']}") is not None
        assert fake_db.get(LEASE) is None


class TestRelaunch:
    """POST /leads/prospection: a running file without progress"""

    @staticmethod
    def store_running_file(fake_db: FakeFirestore, updated_at: str) -> dict[str, Any]:
        """A running file at row 51, last moved forward at `updated_at`."""
        stored = {
            "file_id": FILE_ID, "index": 51, "status": "running", "created_at": PAST,
            "updated_at": updated_at, "batch_date": updated_at[:10], "rows_today": 50,
        }
        fake_db.documents[document()] = dict(stored)
        return stored

    async def test_running_file_without_progress_for_5_days_is_relaunched(
        self, client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy,
    ) -> None:
        """A running file whose last progress was 5 days ago is launched again like a failed
        one: 202, still running at row 51, and a new job is published for it.
        """
        self.store_running_file(fake_db, updated_at="2026-12-04T09:00:00Z")

        response = await client.post("/leads/prospection", json={"file_id": FILE_ID})

        assert response.status_code == 202
        [published] = publish_spy.messages
        assert (published["job_type"], published["payload"]) == ("prospect_leads", {"file_id": FILE_ID})
        assert response.json()["data"] == {"file_id": FILE_ID, "job_id": published["job_id"]}
        stored = fake_db.get(document())
        assert (stored["status"], stored["index"], stored["created_at"]) == ("running", 51, PAST)
        assert stored["updated_at"] > "2026-12-04T09:00:00Z"

    async def test_running_file_with_progress_2_days_ago_returns_409(
        self, client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy,
    ) -> None:
        """A running file that moved forward 2 days ago is still in progress: 409, nothing
        published, the file unchanged. [already green: guard, 409 as before 4b]
        """
        before = self.store_running_file(fake_db, updated_at="2026-12-07T09:00:00Z")

        response = await client.post("/leads/prospection", json={"file_id": FILE_ID})

        assert response.status_code == 409
        assert publish_spy.messages == []
        assert fake_db.get(document()) == before
