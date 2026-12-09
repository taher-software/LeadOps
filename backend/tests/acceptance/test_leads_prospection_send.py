"""
leads-prospection, slice 2b: the job emails the Azibodin invitation to the next 50 rows of the file.

Covers app/async_jobs/prospect_leads (batch, counts, raw_leads index and status) and app/email
(sender, invitation, classification of the Resend errors), through the worker route POST /pubsub_job.
Resend is faked below its SDK (tests/fakes.py FakeResend), so the SDK raises its real errors.
Not covered (C items): rows sent again after a relaunch more than 24 h later, rendering in mail
clients, deliverability, Resend keeping its answers less than 24 h, real Resend calls.
"""

import base64
import csv
import hashlib
import html
import io
import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from itsdangerous import URLSafeTimedSerializer

from tests.fakes import FakeDrive, FakeFirestore, FakeResend, PublishSpy

FILE_ID = "1AbC_drive-file"
DOCUMENT = f"raw_leads/{FILE_ID}"
PAST = "2026-01-05T09:00:00Z"
SUBJECT = "Souhaitez-vous découvrir des cas d'utilisation concrets de l'IA ?"
CAMPAIGN = "ai_video_demonstrations_nov_2026"
SALT = "azibodin-video-newsletter"

type Job = dict[str, Any]


def leads_csv(*emails: str) -> bytes:
    """A CSV with one lead per address, in order; row n is the n-th address."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["denomination", "email"])
    writer.writerows([f"Company {n}", email] for n, email in enumerate(emails, start=1))
    return out.getvalue().encode()


def numbered(first: int, last: int) -> list[str]:
    """Addresses lead01@example.tn ... of the rows first to last."""
    return [f"lead{n:02d}@example.tn" for n in range(first, last + 1)]


def key_of(address: str) -> str:
    return hashlib.sha256(address.encode()).hexdigest()


@pytest.fixture
async def job(client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy) -> Job:
    """The message published by a launch made in the past; the file is running at row 1."""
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


async def test_small_file_is_sent_to_every_lead_and_completed(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """A file of 3 leads: each gets the invitation once, in order, and the file is completed."""
    drive.files[FILE_ID] = leads_csv(*numbered(1, 3))

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json() == {
        "status": "success", "data": {"file_id": FILE_ID, "sent": 3, "not_sent": 0},
    }
    assert resend_api.sent == numbered(1, 3)
    after = fake_db.get(DOCUMENT)
    assert (after["status"], after["index"]) == ("completed", 4)
    assert after["updated_at"] > PAST


async def test_sixty_rows_send_the_first_fifty_and_stay_running(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """A file of 60 leads: rows 1 to 50 are sent, the file waits at row 51, still running."""
    drive.files[FILE_ID] = leads_csv(*numbered(1, 60))

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 50, "not_sent": 0}
    assert resend_api.sent == numbered(1, 50)
    after = fake_db.get(DOCUMENT)
    assert (after["status"], after["index"]) == ("running", 51)


async def test_file_at_row_51_sends_rows_51_to_60_and_completes(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """A file already processed up to row 50 sends only rows 51 to 60, then is completed."""
    drive.files[FILE_ID] = leads_csv(*numbered(1, 60))
    fake_db.documents[DOCUMENT]["index"] = 51

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 10, "not_sent": 0}
    assert resend_api.sent == numbered(51, 60)
    after = fake_db.get(DOCUMENT)
    assert (after["status"], after["index"]) == ("completed", 61)


async def test_file_with_only_a_header_is_completed_without_sending(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """A file with no lead at all is completed at once, and nothing is sent."""
    drive.files[FILE_ID] = leads_csv()

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 0, "not_sent": 0}
    assert resend_api.calls == []
    assert fake_db.get(DOCUMENT)["status"] == "completed"


async def test_empty_and_invalid_addresses_are_not_sent_but_count_in_the_fifty(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """Empty or malformed addresses get no email, but each one uses a place among the 50 rows."""
    invalid = [
        "",
        "no-at-sign.example.tn",
        "ali@@example.tn",
        "ali sami@example.tn",
        "ali@example.tn;sami@example.tn",
        "ali/sami@example.tn",
        "ali@localhost",
        "@example.tn",
        "ali@.tn",
        "ali\tsami@example.tn",
    ]
    drive.files[FILE_ID] = leads_csv(*invalid, *numbered(11, 60))

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 40, "not_sent": 10}
    assert [call["to"] for call in resend_api.calls] == numbered(11, 50)
    assert fake_db.get(DOCUMENT)["index"] == 51


async def test_address_refused_by_resend_is_skipped_and_the_others_are_sent(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """When Resend refuses one address, that lead is skipped and the next ones are still sent."""
    drive.files[FILE_ID] = leads_csv(*numbered(1, 3))
    resend_api.refused.add("lead02@example.tn")

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 2, "not_sent": 1}
    assert resend_api.sent == ["lead01@example.tn", "lead03@example.tn"]
    assert fake_db.get(DOCUMENT)["status"] == "completed"


@pytest.mark.parametrize(
    "error", [(401, "missing_api_key"), (422, "invalid_from_address")], ids=["401", "422-from"]
)
async def test_sender_configuration_error_stops_the_batch_and_marks_the_file_failed(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore, error: tuple[int, str],
) -> None:
    """A wrong sender setup (bad key, bad sender address) stops at the first email: file failed."""
    drive.files[FILE_ID] = leads_csv(*numbered(1, 3))
    resend_api.error = error

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert len(resend_api.calls) == 1
    after = fake_db.get(DOCUMENT)
    assert (after["status"], after["index"]) == ("failed", 1)


async def test_missing_email_setting_marks_the_file_failed_without_sending(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore, unset_setting: Callable[[str], None],
) -> None:
    """Without the Resend API key nothing is sent, and the file is marked failed at row 1."""
    drive.files[FILE_ID] = leads_csv(*numbered(1, 3))
    unset_setting("RESEND_API_KEY")

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert resend_api.calls == []
    after = fake_db.get(DOCUMENT)
    assert (after["status"], after["index"]) == ("failed", 1)


async def test_resend_outage_returns_503_and_retries_never_email_anyone_twice(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """Resend breaks down after one email: 3 attempts, then 503; the lead already sent is tracked
    and not requested again, the failing lead is retried with the same email and key, and the
    file stays running.
    """
    drive.files[FILE_ID] = leads_csv(*numbered(1, 2))
    resend_api.down_after = 1

    response = await deliver(client, job)

    assert response.status_code == 503
    assert response.json()["error"]["type"] == "RetryExhausted"
    assert resend_api.sent == ["lead01@example.tn"]
    for address, attempts in (("lead01@example.tn", 1), ("lead02@example.tn", 3)):
        calls = [call for call in resend_api.calls if call["to"] == address]
        assert len(calls) == attempts
        assert {call["idempotency_key"] for call in calls} == {key_of(address)}
        assert len({(call["subject"], call["html"]) for call in calls}) == 1
    after = fake_db.get(DOCUMENT)
    assert (after["status"], after["index"]) == ("running", 1)


async def test_redelivered_message_sends_nothing_again(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend
) -> None:
    """A message delivered twice is answered as a success twice, but each lead gets one email."""
    drive.files[FILE_ID] = leads_csv(*numbered(1, 2))

    first = await deliver(client, job)
    second = await deliver(client, job)

    assert (first.json()["status"], second.json()["status"]) == ("success", "success")
    assert len(resend_api.calls) == 2


async def test_invitation_has_the_subject_and_signed_yes_and_no_links(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    email_settings: dict[str, str],
) -> None:
    """The email goes to the cleaned-up address, with the campaign subject and yes / no links
    whose token, signed with the newsletter secret, names this address and the campaign.
    """
    drive.files[FILE_ID] = leads_csv("  Ali@Example.TN ")

    await deliver(client, job)

    [call] = resend_api.calls
    assert call["to"] == "ali@example.tn"
    assert call["from"] == email_settings["RESEND_FROM"]
    assert call["subject"] == SUBJECT
    assert call["idempotency_key"] == key_of("ali@example.tn")
    hrefs = [html.unescape(href) for href in re.findall(r"href=[\"']([^\"']+)", call["html"])]
    page = f"{email_settings['NEWSLETTER_BASE_URL']}/newsletter-response"
    links = [urlsplit(href) for href in hrefs if href.startswith(page)]
    answers = {parse_qs(link.query)["answer"][0] for link in links}
    assert answers == {"yes", "no"}
    serializer = URLSafeTimedSerializer(email_settings["NEWSLETTER_SECRET_KEY"], salt=SALT)
    for link in links:
        token = serializer.loads(parse_qs(link.query)["token"][0])
        assert (token["email"], token["campaign"]) == ("ali@example.tn", CAMPAIGN)
