"""
leads-prospection, slice 3a: after a batch, the track file `track_prospection.csv` is on Drive.

Covers app/async_jobs/prospect_leads (track file read before the batch, written after it),
app/async_jobs/track_file (columns, merge of the rows, strict parsing: D1), app/gcp/drive
(find_files, update, the canEdit capability: D2) and the alert to ADMIN_EMAIL sent by app/email
when the job marks the file failed (A3, A4), through the worker route POST /pubsub_job. Drive is
faked below its SDK (tests/fakes.py FakeDrive: search, metadata, create, update, download), so the
real DriveClient builds the requests; Resend is faked below its SDK (FakeResend), so the alert is
seen as one more email request.
ADMIN_EMAIL is set for this module only; the earlier slices run without it.
Not covered here, slice 3b: an address already in the track file or earlier in the batch is not
emailed; a retry or relaunch does not append rows twice; the track file uploaded when the batch
stops early; the alert of a sender configuration error. Not covered: the wording of the alert
beyond its recipient and file_id (A4 "merge, never delete both" is read at code review), a failing
alert. Not covered (C items): two files processed at the same moment, a track file edited during a
batch, a track file over 10 MB, rows reordered in the source between two launches, both track
files deleted after a name conflict.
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


def read_track(content: bytes) -> tuple[list[str], list[Row]]:
    """Header and rows of a track file, as read by a person opening it."""
    reader = csv.reader(io.StringIO(content.decode("utf-8-sig")))
    header, *rows = list(reader)
    return header, [dict(zip(header, row, strict=True)) for row in rows]


def track_files(drive: FakeDrive) -> list[str]:
    """Ids of the files named track_prospection.csv, oldest first."""
    return drive.named(TRACK)


def the_track_file(drive: FakeDrive) -> str:
    """Id of the one track file on Drive."""
    found = track_files(drive)
    assert len(found) == 1, f"{len(found)} files named {TRACK} on Drive, expected 1"
    return found[0]


def lead_emails(resend_api: FakeResend) -> list[dict[str, Any]]:
    """Email requests made to anyone but the admin."""
    return [call for call in resend_api.calls if call["to"] != ADMIN]


def assert_one_alert(resend_api: FakeResend, leads: list[Row]) -> dict[str, Any]:
    """Exactly one email went to the admin; it names the file and no lead address."""
    alerts = [call for call in resend_api.calls if call["to"] == ADMIN]
    assert len(alerts) == 1, f"{len(alerts)} alerts sent to ADMIN_EMAIL, expected 1"
    [alert] = alerts
    assert FILE_ID in alert["html"]
    text = f"{alert['subject']}\n{alert['html']}".lower()
    assert [row["email"] for row in leads if row["email"].lower() in text] == []
    return alert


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


async def test_first_batch_creates_the_track_file_with_one_row_per_lead(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive
) -> None:
    """With no track file yet, the batch creates track_prospection.csv in the Drive folder,
    with the fixed columns and one row per lead marked sent.
    """
    leads = [lead(1), lead(2), lead(3)]
    drive.files[FILE_ID] = to_csv(EXPECTED, leads)

    response = await deliver(client, job)

    assert response.json() == {
        "status": "success", "data": {"file_id": FILE_ID, "sent": 3, "not_sent": 0},
    }
    track_id = the_track_file(drive)
    assert drive.meta[track_id]["parents"] == [FOLDER]
    header, rows = read_track(drive.files[track_id])
    assert header == TRACK_HEADER
    assert rows == [tracked(row) for row in leads]


async def test_missing_source_columns_are_empty_and_extra_columns_are_dropped(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive
) -> None:
    """A source with only some of the fields, plus a column of its own: the missing fields are
    empty in the track file, and the extra column does not appear.
    """
    source = {"denomination": "Company 1", "email": "lead01@example.tn", "ville": "Sousse"}
    drive.files[FILE_ID] = to_csv(["denomination", "ville", "email"], [source])

    await deliver(client, job)

    track_id = the_track_file(drive)
    header, rows = read_track(drive.files[track_id])
    assert header == TRACK_HEADER
    assert rows == [tracked({"denomination": "Company 1", "email": "lead01@example.tn"})]


async def test_rows_not_sent_are_tracked_with_sent_empty(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend
) -> None:
    """A lead with an invalid address, and one refused by Resend, are in the track file too,
    with `sent` left empty.
    """
    leads = [lead(1), lead(2, email="no-at-sign.example.tn"), lead(3)]
    drive.files[FILE_ID] = to_csv(EXPECTED, leads)
    resend_api.refused.add("lead03@example.tn")

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 1, "not_sent": 2}
    track_id = the_track_file(drive)
    _, rows = read_track(drive.files[track_id])
    assert rows == [tracked(leads[0]), tracked(leads[1], sent=""), tracked(leads[2], sent="")]


async def test_existing_track_file_is_updated_in_place_keeping_its_rows_and_manual_edits(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive
) -> None:
    """An existing track file keeps its id and its rows as they were, manual `interested` and
    `validated` values included; the leads of the batch are added after them.
    """
    old_rows = [
        tracked(lead(71), interested="oui", validated="non, rappeler en mars"),
        tracked(lead(72), sent=""),
    ]
    track_id = drive.add_file(
        TRACK, to_csv(TRACK_HEADER, old_rows), folder=FOLDER, created_time="2026-02-01T08:00:00Z"
    )
    leads = [lead(1), lead(2)]
    drive.files[FILE_ID] = to_csv(EXPECTED, leads)

    await deliver(client, job)

    assert track_files(drive) == [track_id]
    header, rows = read_track(drive.files[track_id])
    assert header == TRACK_HEADER
    assert rows == [*old_rows, tracked(leads[0]), tracked(leads[1])]


UNREADABLE_TRACK_FILES = {
    "no-sent-column": to_csv([*EXPECTED, "interested", "validated"], [tracked(lead(71))]),
    "no-email-column": to_csv(
        [field for field in TRACK_HEADER if field != "email"], [tracked(lead(71))]
    ),
    "empty": b"",
    "not-utf8": to_csv(TRACK_HEADER, []) + "TN0071,Société 71,,,,,lead71@example.tn,,,yes,,\n"
    .encode("latin-1"),
}


@pytest.mark.parametrize("content", UNREADABLE_TRACK_FILES.values(), ids=UNREADABLE_TRACK_FILES)
async def test_unreadable_track_file_stops_the_file_and_is_left_untouched(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore, content: bytes,
) -> None:
    """A track file that cannot be read (no `sent` or `email` column, empty, not UTF-8): no lead
    is emailed, the leads file is marked failed, the track file is not overwritten, and the admin
    gets one alert.
    """
    track_id = drive.add_file(TRACK, content, folder=FOLDER, created_time="2026-02-01T08:00:00Z")
    leads = [lead(1), lead(2)]
    drive.files[FILE_ID] = to_csv(EXPECTED, leads)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert lead_emails(resend_api) == []
    assert fake_db.get(DOCUMENT)["status"] == "failed"
    assert track_files(drive) == [track_id]
    assert drive.files[track_id] == content
    assert_one_alert(resend_api, leads)


def two_track_files(drive: FakeDrive) -> dict[str, bytes]:
    """Two files named track_prospection.csv in the folder; their contents by id."""
    contents = {
        "2026-02-01T08:00:00Z": to_csv(TRACK_HEADER, [tracked(lead(71))]),
        "2026-03-01T08:00:00Z": to_csv(TRACK_HEADER, [tracked(lead(72))]),
    }
    return {
        drive.add_file(TRACK, content, folder=FOLDER, created_time=created): content
        for created, content in contents.items()
    }


async def test_two_track_files_stop_the_file_and_alert_the_admin(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """Two files named track_prospection.csv in the folder: no lead is emailed, the leads file is
    marked failed, both track files stay as they were, and the admin gets one alert naming the
    file (it asks to merge them into one, never to delete both).
    """
    before = two_track_files(drive)
    leads = [lead(1), lead(2)]
    drive.files[FILE_ID] = to_csv(EXPECTED, leads)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert lead_emails(resend_api) == []
    assert fake_db.get(DOCUMENT)["status"] == "failed"
    assert track_files(drive) == list(before)
    assert {track_id: drive.files[track_id] for track_id in before} == before
    assert_one_alert(resend_api, leads)


async def test_refused_source_file_alerts_the_admin(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """A leads file refused when read (here, no `email` column): the file is marked failed and
    the admin gets one alert naming it.
    """
    leads = [lead(1)]
    drive.files[FILE_ID] = to_csv([field for field in EXPECTED if field != "email"], leads)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert fake_db.get(DOCUMENT)["status"] == "failed"
    assert_one_alert(resend_api, leads)


async def test_without_admin_email_a_failure_sends_no_alert_and_still_answers_failed(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore, unset_setting: Callable[[str], None],
) -> None:
    """With ADMIN_EMAIL not configured, two track files still stop the leads file as failed;
    no email at all is sent, and the job does not crash.
    """
    unset_setting("ADMIN_EMAIL")
    two_track_files(drive)
    drive.files[FILE_ID] = to_csv(EXPECTED, [lead(1)])

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert fake_db.get(DOCUMENT)["status"] == "failed"
    assert resend_api.calls == []


async def test_track_file_in_the_trash_or_in_another_folder_is_not_used(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive
) -> None:
    """A track file in the trash, or in another folder, is ignored: a new one is created in the
    configured folder, and the other two stay as they were.
    """
    old_content = to_csv(TRACK_HEADER, [tracked(lead(71))])
    trashed = drive.add_file(
        TRACK, old_content, folder=FOLDER, created_time="2026-02-01T08:00:00Z", trashed=True
    )
    elsewhere = drive.add_file(
        TRACK, old_content, folder="another-folder", created_time="2026-02-01T08:00:00Z"
    )
    drive.files[FILE_ID] = to_csv(EXPECTED, [lead(1)])

    await deliver(client, job)

    new = [file_id for file_id in track_files(drive) if file_id not in (trashed, elsewhere)]
    assert len(new) == 1
    created = new[0]
    assert drive.meta[created]["parents"] == [FOLDER]
    assert read_track(drive.files[created])[1] == [tracked(lead(1))]
    assert (drive.files[trashed], drive.files[elsewhere]) == (old_content, old_content)


async def test_without_a_configured_folder_the_track_file_is_created_at_the_root(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When no Drive folder is configured, the track file is created at the root of My Drive."""
    monkeypatch.delenv("DRIVE_FOLDER_ID")
    forget_settings()
    drive.files[FILE_ID] = to_csv(EXPECTED, [lead(1)])

    await deliver(client, job)

    track_id = the_track_file(drive)
    assert drive.meta[track_id]["parents"] == ["root"]


async def test_track_file_with_a_stray_quote_stops_the_file_and_is_left_untouched(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """A track file with an unclosed double quote in a row: no lead is emailed, the leads file is
    marked failed, the track file is not overwritten, and the admin gets one alert.
    """
    content = to_csv(TRACK_HEADER, []) + (
        'TN0071,Company 71,,,,,lead71@example.tn,,,"yes,,\n'
        "TN0072,Company 72,,,,,lead72@example.tn,,,yes,,\n"
        "TN0073,Company 73,,,,,lead73@example.tn,,,,,\n"
    ).encode()
    track_id = drive.add_file(TRACK, content, folder=FOLDER, created_time="2026-02-01T08:00:00Z")
    leads = [lead(1), lead(2)]
    drive.files[FILE_ID] = to_csv(EXPECTED, leads)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert lead_emails(resend_api) == []
    assert fake_db.get(DOCUMENT)["status"] == "failed"
    assert track_files(drive) == [track_id]
    assert drive.files[track_id] == content
    assert_one_alert(resend_api, leads)


async def test_track_file_the_account_cannot_edit_stops_the_file_before_any_email(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """A track file the Drive account can read but not edit: no lead is emailed, the leads file
    is marked failed, the track file stays as it was, and the admin gets one alert.
    """
    content = to_csv(TRACK_HEADER, [tracked(lead(71))])
    track_id = drive.add_file(TRACK, content, folder=FOLDER, created_time="2026-02-01T08:00:00Z")
    drive.read_only.add(track_id)
    leads = [lead(1), lead(2)]
    drive.files[FILE_ID] = to_csv(EXPECTED, leads)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert lead_emails(resend_api) == []
    assert fake_db.get(DOCUMENT)["status"] == "failed"
    assert track_files(drive) == [track_id]
    assert drive.files[track_id] == content
    assert_one_alert(resend_api, leads)


async def test_track_file_refused_by_drive_at_the_final_write_marks_the_file_failed(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore,
) -> None:
    """Drive refuses the final write of the track file (403, storage full): the job answers
    failed, not a retry, the leads file is marked failed, and the admin gets one alert.
    """
    drive.add_file(
        TRACK, to_csv(TRACK_HEADER, [tracked(lead(71))]), folder=FOLDER,
        created_time="2026-02-01T08:00:00Z",
    )
    drive.quota_exceeded = True
    leads = [lead(1), lead(2)]
    drive.files[FILE_ID] = to_csv(EXPECTED, leads)

    response = await deliver(client, job)

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert fake_db.get(DOCUMENT)["status"] == "failed"
    assert_one_alert(resend_api, leads)
