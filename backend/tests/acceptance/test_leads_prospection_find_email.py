"""
leads-prospection, slice 5a: a lead without email gets the address an AI web search finds, kept
only when that exact address is written on the page the AI cites; it is then emailed and tracked
like any other lead.

Covers app/async_jobs/prospect_leads (when a search is made, the found address written in the
`email` column of the track row and checked against the addresses already emailed, the
checkpoints cleared on a successful exit), app/async_jobs/agents/find_email (one search per row,
MEDIUM tier, web search tool, check of the address against its source page, checkpoint
`llm_checkpoints/{job_id}:{row}`) and app/llm (client, settings), through the worker route
POST /pubsub_job.

Fakes: OpenAI below its SDK (tests/fakes.py FakeOpenAI, `llm_fake`: the AI answer per company
name, null by default); the source pages through the getter `get_page_fetcher` of
app/core/web_page (FakePages, `web_pages`: unknown page = not fetched); Drive and Resend below
their SDK. "No email" is asserted on the requests made to Resend (`requested`), never on what
Resend really delivered.

Not covered here (slice 5b): LLM errors (429, 5xx, timeout, 400...), invalid output and its
correction, a missing OpenAI setting, the httpx page fetcher and its URL safety rules, the limit
of 10 searches at a time. Not covered: the prompt wording; the clear on the other successful
exits (daily cap, weekend, marker found).

Already green before 5a, kept as guards: tests 4 and 5 (no search for a lead without company
name, or with its email cell filled): no search is made yet at all.

Not covered (C items): checkpoints of a failed job never
cleared, a relaunched file searching its failed batch again, an address of another company on
the cited page, obfuscated addresses.
"""

import base64
import csv
import io
import json
import logging
from typing import Any

import httpx
import pytest

from app import gcp
from app.core.config import get_settings
from app.core.logging import JsonFormatter
from tests.fakes import FakeDrive, FakeFirestore, FakeOpenAI, FakePages, FakeResend, PublishSpy

FILE_ID = "1AbC_drive-file"
DOCUMENT = f"raw_leads/{FILE_ID}"
PAST = "2026-01-05T09:00:00Z"
FOLDER = "folder-leads"
TRACK = "track_prospection.csv"
CHECKPOINTS = "llm_checkpoints"
EXPECTED = [
    "ident", "denomination", "activite", "telephone", "gouvernorat", "responsable", "email",
    "telephone_detail", "url",
]
TRACK_HEADER = [*EXPECTED, "sent", "interested", "validated"]

ALPHA = "Usine Alpha"
ALPHA_EMAIL = "direction@alpha.example"
ALPHA_PAGE = "https://alpha.example/contact"
DIRECTORY_PAGE = "https://annuaire-industrie.example/usine-alpha"
BETA = "Usine Beta"
GAMMA = "Usine Gamma"
GROUP_EMAIL = "groupe@beta.example"
GROUP_PAGE = "https://beta.example/groupe"

type Job = dict[str, Any]
type Row = dict[str, str]


@pytest.fixture(autouse=True)
def drive_folder(monkeypatch: pytest.MonkeyPatch) -> str:
    """The Drive folder of the track file, as configured in production."""
    monkeypatch.setenv("DRIVE_FOLDER_ID", FOLDER)
    for getter in (get_settings, gcp.get_drive_client, gcp.get_async_drive_client):
        getter.cache_clear()
    return FOLDER


def lead(n: int, **values: str) -> Row:
    """Lead n of a source file, every expected field filled; overrides replace some values."""
    return {
        "ident": f"TN{n:04d}",
        "denomination": f"Company {n}",
        "activite": "Industrie",
        "telephone": f"+216 71 000 {n:03d}",
        "gouvernorat": "Sfax",
        "responsable": f"Manager {n}",
        "email": f"lead{n:02d}@example.tn",
        "telephone_detail": f"poste {n}",
        "url": f"https://company{n}.example.tn",
        **values,
    }


def no_email(n: int, company: str) -> Row:
    """Lead n with an empty `email` cell and this company name."""
    return lead(n, email="", denomination=company)


def page(*addresses: str) -> str:
    """A web page showing these addresses in its text."""
    lines = "".join(f"<p>Contact : {address}</p>" for address in addresses)
    return f"<html><body><h1>Nous contacter</h1>{lines}</body></html>"


def to_csv(columns: list[str], rows: list[Row]) -> bytes:
    """A UTF-8 CSV with these columns, in this order; a value missing from a row is empty."""
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()


def source(*leads: Row) -> bytes:
    """The leads file holding these leads, in this order."""
    return to_csv(EXPECTED, list(leads))


def tracked(row: Row, sent: str = "yes", email: str | None = None) -> Row:
    """The track row of a lead; `email`: the address the job wrote in place of an empty cell."""
    values = {field: row.get(field, "") for field in EXPECTED}
    if email is not None:
        values["email"] = email
    return {**values, "sent": sent, "interested": "", "validated": ""}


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


def requested(resend_api: FakeResend, since: int = 0) -> list[str]:
    """Addresses of the email requests made to Resend, accepted or refused alike."""
    return [call["to"] for call in resend_api.calls[since:]]


def checkpoints(fake_db: FakeFirestore) -> list[str]:
    """Paths of the AI checkpoints stored in Firestore."""
    return sorted(path for path in fake_db.documents if path.startswith(f"{CHECKPOINTS}/"))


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


async def test_address_found_on_its_page_is_emailed_and_written_in_the_track(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    llm_fake: FakeOpenAI, web_pages: FakePages,
) -> None:
    """A lead with no email: the AI finds an address on a page of another site than the company's
    (an industry directory) and the address is written on that page, so the lead is emailed at
    that address, and the track row holds it in its `email` column.
    """
    alpha = no_email(1, ALPHA)
    drive.files[FILE_ID] = source(alpha, lead(2))
    llm_fake.answer(ALPHA, ALPHA_EMAIL, DIRECTORY_PAGE)
    web_pages.pages[DIRECTORY_PAGE] = page(ALPHA_EMAIL)

    response = await deliver(client, job)

    assert response.json() == {
        "status": "success", "data": {"file_id": FILE_ID, "sent": 2, "not_sent": 0},
    }
    assert web_pages.fetched == [DIRECTORY_PAGE]
    assert requested(resend_api) == [ALPHA_EMAIL, "lead02@example.tn"]
    assert track_rows(drive) == [tracked(alpha, email=ALPHA_EMAIL), tracked(lead(2))]


async def test_address_not_written_as_such_on_its_page_is_not_emailed(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    llm_fake: FakeOpenAI, web_pages: FakePages,
) -> None:
    """The cited page only shows a longer address containing the AI's one
    (sales.direction@alpha.example): the AI address is not kept, no email, `email` stays empty.
    """
    alpha = no_email(1, ALPHA)
    drive.files[FILE_ID] = source(alpha)
    llm_fake.answer(ALPHA, ALPHA_EMAIL, ALPHA_PAGE)
    web_pages.pages[ALPHA_PAGE] = page(f"sales.{ALPHA_EMAIL}")

    response = await deliver(client, job)

    assert web_pages.fetched == [ALPHA_PAGE]
    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 0, "not_sent": 1}
    assert requested(resend_api) == []
    assert track_rows(drive) == [tracked(alpha, sent="")]


async def test_ai_finding_nothing_sends_no_email(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    llm_fake: FakeOpenAI,
) -> None:
    """The AI answers null (no address found): one search is made, no email, `email` stays empty."""
    alpha = no_email(1, ALPHA)
    drive.files[FILE_ID] = source(alpha)
    llm_fake.answer(ALPHA, None, None)

    response = await deliver(client, job)

    assert llm_fake.searched(ALPHA) == 1
    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 0, "not_sent": 1}
    assert requested(resend_api) == []
    assert track_rows(drive) == [tracked(alpha, sent="")]


async def test_lead_without_email_nor_company_name_is_not_searched(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    llm_fake: FakeOpenAI,
) -> None:
    """A lead with neither an email nor a company name: no AI search, no email; it is still
    tracked and counted as not sent.
    """
    nameless = lead(1, email="", denomination="")
    drive.files[FILE_ID] = source(nameless, lead(2))

    response = await deliver(client, job)

    assert llm_fake.calls == []
    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 1, "not_sent": 1}
    assert requested(resend_api) == ["lead02@example.tn"]
    assert track_rows(drive) == [tracked(nameless, sent=""), tracked(lead(2))]


async def test_lead_with_an_email_valid_or_not_is_not_searched(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    llm_fake: FakeOpenAI,
) -> None:
    """Leads whose email cell is filled, with a valid address or not ("contact chez alpha"): no AI
    search; the valid one is emailed, the invalid one is not, as before.
    """
    drive.files[FILE_ID] = source(lead(1), lead(2, email="contact chez alpha", denomination=ALPHA))

    response = await deliver(client, job)

    assert llm_fake.calls == []
    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 1, "not_sent": 1}
    assert requested(resend_api) == ["lead01@example.tn"]


async def test_found_address_already_emailed_or_found_twice_gets_one_email_at_most(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    llm_fake: FakeOpenAI, web_pages: FakePages,
) -> None:
    """A found address already marked sent in the track file gets no email; two leads of the batch
    resolving to the same address (a group address) get one email. Each found address is
    written in its lead's track row.
    """
    old_row = tracked(lead(71, email=ALPHA_EMAIL))
    existing_track(drive, [old_row])
    alpha, beta, gamma = no_email(1, ALPHA), no_email(2, BETA), no_email(3, GAMMA)
    drive.files[FILE_ID] = source(alpha, beta, gamma)
    llm_fake.answer(ALPHA, ALPHA_EMAIL, ALPHA_PAGE)
    llm_fake.answer(BETA, GROUP_EMAIL, GROUP_PAGE)
    llm_fake.answer(GAMMA, GROUP_EMAIL, GROUP_PAGE)
    web_pages.pages.update({ALPHA_PAGE: page(ALPHA_EMAIL), GROUP_PAGE: page(GROUP_EMAIL)})

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 1, "not_sent": 2}
    assert requested(resend_api) == [GROUP_EMAIL]
    assert track_rows(drive) == [
        old_row,
        tracked(alpha, sent="", email=ALPHA_EMAIL),
        tracked(beta, email=GROUP_EMAIL),
        tracked(gamma, sent="", email=GROUP_EMAIL),
    ]


async def test_retries_after_an_email_outage_pay_no_search_twice(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
    fake_db: FakeFirestore, llm_fake: FakeOpenAI, web_pages: FakePages,
) -> None:
    """Resend is down: the 3 attempts end in 503 and the search result stays stored; once Resend is
    back, the redelivered message emails the found address. One AI search in all.
    """
    drive.files[FILE_ID] = source(no_email(1, ALPHA), lead(2))
    llm_fake.answer(ALPHA, ALPHA_EMAIL, ALPHA_PAGE)
    web_pages.pages[ALPHA_PAGE] = page(ALPHA_EMAIL)
    resend_api.down_after = 0

    outage = await deliver(client, job)

    assert outage.status_code == 503
    assert llm_fake.searched(ALPHA) == 1
    assert len(checkpoints(fake_db)) == 1
    assert checkpoints(fake_db)[0].startswith(f"{CHECKPOINTS}/{job['job_id']}:")

    resend_api.down_after = None
    before = len(resend_api.calls)

    redelivered = await deliver(client, job)

    assert redelivered.json()["data"] == {"file_id": FILE_ID, "sent": 2, "not_sent": 0}
    assert requested(resend_api, since=before) == [ALPHA_EMAIL, "lead02@example.tn"]
    assert llm_fake.searched(ALPHA) == 1


async def test_successful_job_clears_its_own_search_checkpoints_only(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, fake_db: FakeFirestore,
    llm_fake: FakeOpenAI, web_pages: FakePages,
) -> None:
    """After a successful batch with a search, the job's AI checkpoints are deleted; those of
    another job (still failing elsewhere) are left as they are.
    """
    other = f"{CHECKPOINTS}/other-job:1"
    fake_db.documents[other] = {
        "job_id": "other-job", "created_at": "2026-12-09T08:00:00Z",
        "updated_at": "2026-12-09T08:00:00Z",
    }
    drive.files[FILE_ID] = source(no_email(1, ALPHA))
    llm_fake.answer(ALPHA, ALPHA_EMAIL, ALPHA_PAGE)
    web_pages.pages[ALPHA_PAGE] = page(ALPHA_EMAIL)

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 1, "not_sent": 0}
    assert llm_fake.searched(ALPHA) == 1
    assert checkpoints(fake_db) == [other]


async def test_search_uses_the_medium_model_with_web_search_and_logs_no_address(
    client: httpx.AsyncClient, job: Job, drive: FakeDrive, llm_fake: FakeOpenAI,
    web_pages: FakePages, caplog: pytest.LogCaptureFixture,
) -> None:
    """The search is one call to the model set as MEDIUM (LLM_MODEL_MEDIUM) with the web search
    tool on; neither the found address nor its source page appears in the logs.
    """
    drive.files[FILE_ID] = source(no_email(1, ALPHA))
    llm_fake.answer(ALPHA, ALPHA_EMAIL, ALPHA_PAGE)
    web_pages.pages[ALPHA_PAGE] = page(ALPHA_EMAIL)
    caplog.set_level(logging.INFO)

    response = await deliver(client, job)

    assert response.json()["data"] == {"file_id": FILE_ID, "sent": 1, "not_sent": 0}
    [call] = llm_fake.calls
    assert call["model"] == "test-model-medium"
    assert any(tool.startswith("web_search") for tool in call["tools"])
    logs = "\n".join(JsonFormatter().format(record) for record in caplog.records)
    assert ALPHA_EMAIL not in logs
    assert ALPHA_PAGE not in logs
