"""
leads-prospection, slice 3b: an address never gets two emails, and the track file is kept when
the batch stops early.

Covers app/async_jobs/prospect_leads (addresses already emailed are skipped before the send; the
track file uploaded when the batch stops early: A2) and app/async_jobs/track_file (already emailed
= normalized `email` of the track rows whose `sent` is `yes`; merge of the skipped rows), through
the worker route POST /pubsub_job. Drive is faked below its SDK (tests/fakes.py FakeDrive), Resend
below its SDK (FakeResend). "No email" is asserted on the requests made to Resend (`requested`,
read from `resend_api.calls`, refused requests included), never on what Resend really delivered
(`resend_api.sent`), so the Resend idempotency key (a 24 h safety net only) can never make a test
pass.
ADMIN_EMAIL is set for this module, so the alert attempt of a sender configuration error is seen.

Already green before 3b, kept as guards: a track row with `sent` empty does not block its address
(test 4, merge rule of 3a). Test 5 is half regression: its "no row appended twice" assertion is
already green (3a merge) and is checked first; it is red only on "no one emailed again".

Not covered: the failure of the early-stop upload itself (D1 of gate.triage 3b, undecided); the
wording of the alert. Not covered (C items): two files processed at the same moment, a track file
edited by hand during a batch, a track file over 10 MB, rows reordered in the source between two
launches, Drive down for more than 24 h right after a batch (A1).
"""

import base64
import csv
import importlib
import importlib.util
import io
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import requests

from app import gcp
from app.core.config import get_settings
from tests.fakes import FakeDrive, FakeFirestore, FakeResend, PublishSpy

FILE_ID = "1AbC_drive-file"
DOCUMENT = f"raw_leads/{FILE_ID}"
PAST = "2026-01-05T09:00:00Z"
FOLDER = "folder-leads"
TRACK = "track_prospection.csv"
EXPECTED = [
    "ident", "denomination", "activite", "telephone", "gouvernorat", "responsable", "email",
    "telephone_detail", "url",
]
TRACK_HEADER = [*EXPECTED, "sent", "interested", "validated"]
ADMIN = "admin@azibodin.example"
SENDER_REVOKED = (403, "invalid_api_key")

type Job = dict[str, Any]
type Row = dict[str, str]


@pytest.fixture(autouse=True)
def drive_folder(monkeypatch: pytest.MonkeyPatch) -> str:
    """The Drive folder of the track file, as configured in production."""
    monkeypatch.setenv("DRIVE_FOLDER_ID", FOLDER)
    forget_settings()
    return FOLDER


@pytest.fixture(autouse=True)
def admin_email(monkeypatch: pytest.MonkeyPatch, email_settings: dict[str, str]) -> str:
    """The address that receives the alerts, set for this module only."""
    monkeypatch.setenv("ADMIN_EMAIL", ADMIN)
    forget_settings()
    return ADMIN


def forget_settings() -> None:
    for getter in (get_settings, gcp.get_drive_client, gcp.get_async_drive_client):
        getter.cache_clear()
    if importlib.util.find_spec("app.email") is not None:
        importlib.import_module("app.email").get_email_sender.cache_clear()


def lead(n: int, **values: str) -> Row:
    """Lead n of a source file, every expected field filled; overrides replace some values."""
    return {
        "ident": f"TN{n:04d}",
        "denomination": f"Company {n}",
        "activite": "Hôtellerie",
        "telephone": f"+216 71 000 {n:03d}",
        "gouvernorat": "Tunis",
        "responsable": f"Manager {n}",
        "email": f"lead{n:02d}@example.tn",
        "telephone_detail": f"poste {n}",
        "url": f"https://company{n}.example.tn",
        **values,
    }


def to_csv(columns: list[str], rows: list[Row]) -> bytes:
    """A UTF-8 CSV with these columns, in this order; a value missing from a row is empty."""
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()


def tracked(row: Row, sent: str = "yes", interested: str = "", validated: str = "") -> Row:
    """The track row of a lead: every expected field, then the three tracking columns."""
    return {
        **{field: row.get(field, "") for field in EXPECTED},
        "sent": sent, "interested": interested, "validated": validated,
    }


def existing_track(drive: FakeDrive, rows: list[Row]) -> str:
    """A track file already in the Drive folder, written by earlier batches; returns its id."""
    return drive.add_file(
        TRACK, to_csv(TRACK_HEADER, rows), folder=FOLDER, created_time="2026-02-01T08:00:00Z"
    )


def track_rows(drive: FakeDrive) -> list[Row]:
    """Rows of the one track file on Drive, as read by a person opening it."""
    found = drive.named(TRACK)
    assert len(found) == 1, f"{len(found)} files named {TRACK} on Drive, expected 1"
    reader = csv.reader(io.StringIO(drive.files[found[0]].decode("utf-8-sig")))
    header, *rows = list(reader)
    return [dict(zip(header, row, strict=True)) for row in rows]


def numbered(*numbers: int) -> dict[int, Row]:
    """Leads of a source file, keyed by their lead number: leads[1] is lead 1."""
    return {n: lead(n) for n in numbers}


def source(leads: dict[int, Row]) -> bytes:
    """The leads file holding these leads, in lead-number order."""
    return to_csv(EXPECTED, [leads[n] for n in sorted(leads)])


def requested(resend_api: FakeResend, since: int = 0) -> list[str]:
    """Addresses of the email requests made to Resend for leads, accepted or refused alike
    (the admin excluded); `since`: skip the requests made before that count.
    """
    return [call["to"] for call in resend_api.calls[since:] if call["to"] != ADMIN]


@pytest.fixture
def sender_breaks_after(
    monkeypatch: pytest.MonkeyPatch, resend_api: FakeResend
) -> Callable[[int, tuple[int, str]], None]:
    """Resend starts answering `error` to every request once `emails` emails were sent (a key
    revoked during the batch); the alert goes through the same sender, so it fails too.
    """

    class BreakingResend:
        def __init__(self, emails: int, error: tuple[int, str]) -> None:
            self.emails, self.error = emails, error

        def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
            if len(resend_api.sent) >= self.emails:
                resend_api.error = self.error
            return resend_api.request(method, url, **kwargs)

    def install(emails: int, error: tuple[int, str]) -> None:
        monkeypatch.setattr(requests.Session, "request", BreakingResend(emails, error).request)

    return install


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


async def test_address_already_sent_from_another_file_gets_no_email(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend
) -> None:
    """An address marked sent in the track file (by another leads file) gets no email and counts
    as not sent; it is still tracked, with `sent` empty; the other leads are emailed.
    """
    old_row = tracked(lead(71, email="lead02@example.tn"))
    existing_track(drive, [old_row])
    leads = numbered(1, 2, 3)
    drive.files[FILE_ID] = source(leads)

    response = await deliver(client, job)

    assert response.json() == {
        "status": "success", "data": {"file_id": FILE_ID, "sent": 2, "not_sent": 1},
    }
    assert requested(resend_api) == ["lead01@example.tn", "lead03@example.tn"]
    assert track_rows(drive) == [
        old_row, tracked(leads[1]), tracked(leads[2], sent=""), tracked(leads[3]),
    ]


async def test_track_row_typed_by_hand_still_blocks_its_address(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend
) -> None:
    """A track row typed by hand ("Contact@Shop.example " with capitals and a trailing space,
    `sent` = "Yes") blocks the lead whose address is contact@shop.example.
    """
    existing_track(drive, [tracked(lead(71, email="Contact@Shop.example "), sent="Yes")])
    drive.files[FILE_ID] = source({1: lead(1, email="contact@shop.example"), 2: lead(2)})

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 1, "not_sent": 1}
    assert requested(resend_api) == ["lead02@example.tn"]


async def test_same_address_twice_in_one_batch_is_emailed_once(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend
) -> None:
    """Two leads of the same batch share an address (written with different capitals): it gets
    one email; both leads are tracked, the second with `sent` empty.
    """
    leads = {1: lead(1, email="Contact@Shop.example"), 2: lead(2, email="contact@shop.example")}
    drive.files[FILE_ID] = source(leads)

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 1, "not_sent": 1}
    assert requested(resend_api) == ["contact@shop.example"]
    assert [(row["ident"], row["sent"]) for row in track_rows(drive)] == [
        ("TN0001", "yes"), ("TN0002", ""),
    ]


async def test_track_row_not_sent_does_not_block_and_becomes_sent(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend
) -> None:
    """A lead already in the track file with `sent` empty (not emailed last time) is emailed now;
    its row turns to `yes` and no second row is added for it. [already green: 3a merge, guard]
    """
    leads = numbered(1, 2)
    existing_track(drive, [tracked(leads[1], sent="")])
    drive.files[FILE_ID] = source(leads)

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 2, "not_sent": 0}
    assert requested(resend_api) == ["lead01@example.tn", "lead02@example.tn"]
    assert track_rows(drive) == [tracked(leads[1]), tracked(leads[2])]


async def test_relaunch_of_the_same_rows_adds_no_row_and_emails_no_one_again(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore, publish_spy: PublishSpy,
) -> None:
    """The same rows processed a second time (the file relaunched from row 1): the track file
    keeps one row per lead, and no lead is emailed again.
    [row part already green: 3a merge; the email part is 3b]
    """
    leads = numbered(1, 2, 3)
    drive.files[FILE_ID] = source(leads)
    await deliver(client, job)
    fake_db.documents[DOCUMENT].update(status="failed", index=1)
    await client.post("/leads/prospection", json={"file_id": FILE_ID})
    relaunched = publish_spy.messages[-1]
    before = len(resend_api.calls)

    response = await deliver(client, relaunched)

    assert track_rows(drive) == [tracked(leads[1]), tracked(leads[2]), tracked(leads[3])]
    assert requested(resend_api, since=before) == []
    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 0, "not_sent": 3}


async def test_sender_configuration_error_mid_batch_keeps_the_rows_already_sent(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore, sender_breaks_after: Callable[[int, tuple[int, str]], None],
) -> None:
    """The Resend key is revoked after 2 emails: the batch stops at lead 3, the track file is
    still written with leads 1 and 2 marked sent and nothing after, the leads file is marked
    failed, and the alert is tried once; it fails too, and the answer stays failed.
    """
    leads = numbered(1, 2, 3, 4, 5)
    drive.files[FILE_ID] = source(leads)
    sender_breaks_after(2, SENDER_REVOKED)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    # Lead 3 is requested and refused (key revoked): only leads 1 and 2 are sent.
    assert requested(resend_api) == ["lead01@example.tn", "lead02@example.tn", "lead03@example.tn"]
    assert resend_api.sent == ["lead01@example.tn", "lead02@example.tn"]
    assert track_rows(drive) == [tracked(leads[1]), tracked(leads[2])]
    assert fake_db.get(DOCUMENT)["status"] == "failed"
    assert [call["to"] for call in resend_api.calls].count(ADMIN) == 1


async def test_outage_mid_batch_keeps_the_rows_sent_and_redelivery_does_not_resend_them(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend
) -> None:
    """Resend breaks down after 2 emails: 503, and the track file already has leads 1 and 2
    marked sent. Once Resend is back, the redelivered message emails leads 3 to 5 only.
    """
    leads = numbered(1, 2, 3, 4, 5)
    drive.files[FILE_ID] = source(leads)
    resend_api.down_after = 2

    outage = await deliver(client, job)

    # Lead 3 is requested and answered 500 on every attempt: only leads 1 and 2 are sent.
    assert outage.status_code == 503
    assert resend_api.sent == ["lead01@example.tn", "lead02@example.tn"]
    assert track_rows(drive) == [tracked(leads[1]), tracked(leads[2])]

    resend_api.down_after = None
    before = len(resend_api.calls)

    redelivered = await deliver(client, job)

    assert redelivered.json()["data"] == {"file_id": FILE_ID, "sent": 3, "not_sent": 2}
    # No request at all for leads 1 and 2: the Resend idempotency key is not what saves them.
    assert requested(resend_api, since=before) == [
        "lead03@example.tn", "lead04@example.tn", "lead05@example.tn",
    ]
    assert track_rows(drive) == [tracked(leads[n]) for n in (1, 2, 3, 4, 5)]


async def test_outage_refusing_every_request_keeps_the_rows_sent_and_retries_skip_them(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    sender_breaks_after: Callable[[int, tuple[int, str]], None],
) -> None:
    """Resend breaks down after 2 emails and refuses every request, repeated keys included (a real
    outage): 503, the track file has leads 1 and 2 marked sent, and the retries do not ask again.
    """
    leads = numbered(1, 2, 3, 4, 5)
    drive.files[FILE_ID] = source(leads)
    sender_breaks_after(2, (500, "application_error"))

    response = await deliver(client, job)

    assert response.status_code == 503
    assert resend_api.sent == ["lead01@example.tn", "lead02@example.tn"]
    assert track_rows(drive) == [tracked(leads[1]), tracked(leads[2])]
    # Attempt 1 asks for leads 1 to 3; attempts 2 and 3 ask for lead 3 only.
    assert requested(resend_api) == [
        "lead01@example.tn", "lead02@example.tn",
        "lead03@example.tn", "lead03@example.tn", "lead03@example.tn",
    ]
