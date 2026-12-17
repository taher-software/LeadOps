"""
leads-prospection, slice 5b: what happens when the AI search of a missing address goes wrong,
and the source pages the AI cites are fetched safely.

Covers the rule of the developer (2026-12-16): a failed AI search never stops the job, the batch
or the file. app/async_jobs/prospect_leads (a lead whose search fails gets no address, is tracked
and counted, and the batch goes on in the same delivery; after a request or configuration error
the searches not started yet are not made and one admin alert `AlertReason.AI_CONFIG` is sent; a
failed alert never stops; a batch with no lead to search never needs the OpenAI settings),
app/email/alert (the AI configuration alert, naming OpenAI and not Resend), app/llm (the job
client retries transient errors in the SDK: 3 tries in all; 429 `insufficient_quota` is a request
error; invalid output corrected once), app/async_jobs/agents/find_email and app/core/web_page (the
httpx page fetcher: http(s) only, every resolved IP public, checked again on each redirect, 3
redirects at most, 2 MB at most), through the worker route POST /pubsub_job.

Fakes: OpenAI below its SDK (tests/fakes.py FakeOpenAI, `llm_fake`; errors and invalid outputs
through OpenAITrouble, `llm_trouble`, or OpenAIRecovering, `llm_recovering`; the SDK retry waits
are instant, `no_waiting`); the cited pages through the in-memory `web_pages`, except in the
class TestSourcePageSafety, which runs the real fetcher of `get_page_fetcher()` on a fake
web (FakeWeb, `real_web`: names resolved by `app.core.web_page.resolve`, pages served below
httpx's default transport); Drive and Resend below their SDK. "No email" is asserted on the
requests made to Resend for leads (`requested`, the admin excluded).
ADMIN_EMAIL is set for this module, so the alerts are seen.

Not covered: a timeout or connection error (same rule as 429 and 5xx); the prompt wording; the
10 s limit of a page (wall clock) and an overall time limit of the searches (refused, gate.code 5a
D2); a transient failure not checkpointed (searched again on a retry of the job, D1); the wording
of the alert beyond OpenAI named and Resend not named; the shared address check
(behavior unchanged, guarded by the earlier slices).
Not covered (C items): checkpoints of a failed job never cleared, a relaunched file searching its
failed batch again, a lead whose search failed never searched again (D3), an address of another
company on the cited page, obfuscated addresses, a very slow OpenAI exceeding the push deadline
and the lease.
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
from tests.fakes import (
    FakeDrive, FakeFirestore, FakeOpenAI, FakePages, FakeResend, FakeWeb, OpenAIRecovering,
    OpenAITrouble, PublishSpy,
)

FILE_ID = "1AbC_drive-file"
DOCUMENT = f"raw_leads/{FILE_ID}"
PAST = "2026-01-05T09:00:00Z"
FOLDER = "folder-leads"
TRACK = "track_prospection.csv"
ADMIN = "admin@azibodin.example"
EXPECTED = [
    "ident", "denomination", "activite", "telephone", "gouvernorat", "responsable", "email",
    "telephone_detail", "url",
]
TRACK_HEADER = [*EXPECTED, "sent", "interested", "validated"]

ALPHA = "Usine Alpha"
ALPHA_EMAIL = "direction@alpha.example"
ALPHA_PAGE = "https://alpha.example/contact"
BETA = "Usine Beta"
BETA_EMAIL = "contact@beta.example"
BETA_PAGE = "https://beta.example/contact"

PUBLIC_IP = "93.184.215.14"
OTHER_PUBLIC_IP = "93.184.215.15"
TWO_MB = 2 * 1024 * 1024

RATE_LIMITED = (429, "requests", "rate_limit_exceeded")
SERVER_ERROR = (503, "server_error", "service_unavailable")
INVALID_KEY = (401, "invalid_request_error", "invalid_api_key")
NO_CREDIT = (429, "insufficient_quota", "insufficient_quota")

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


def track_rows(drive: FakeDrive) -> list[Row]:
    """Rows of the one track file on Drive, as read by a person opening it."""
    found = drive.named(TRACK)
    assert len(found) == 1, f"{len(found)} files named {TRACK} on Drive, expected 1"
    reader = csv.reader(io.StringIO(drive.files[found[0]].decode("utf-8-sig")))
    header, *rows = list(reader)
    return [dict(zip(header, row, strict=True)) for row in rows]


def requested(resend_api: FakeResend, since: int = 0) -> list[str]:
    """Addresses of the email requests made to Resend for leads (the admin excluded)."""
    return [call["to"] for call in resend_api.calls[since:] if call["to"] != ADMIN]


def alerts(resend_api: FakeResend) -> list[dict[str, Any]]:
    """Email requests made to the admin."""
    return [call for call in resend_api.calls if call["to"] == ADMIN]


def assert_one_ai_alert(resend_api: FakeResend, leads: list[Row]) -> None:
    """Exactly one alert went to the admin: it names the file and OpenAI, not Resend, and no
    lead address.
    """
    found = alerts(resend_api)
    assert len(found) == 1, f"{len(found)} alerts sent to ADMIN_EMAIL, expected 1"
    [alert] = found
    assert FILE_ID in alert["html"]
    text = f"{alert['subject']}\n{alert['html']}".lower()
    assert "openai" in text
    assert "resend" not in text
    assert [row["email"] for row in leads if row["email"] and row["email"] in text] == []


def progress(fake_db: FakeFirestore) -> tuple[str, int]:
    """Status and next row of the leads file."""
    stored = fake_db.get(DOCUMENT)
    return stored["status"], stored["index"]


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


class TestOpenAIFailures:
    """A failed AI search never stops the job, the batch or the file: that lead gets no address
    and the batch goes on.
    """

    @pytest.mark.parametrize("error", [RATE_LIMITED, SERVER_ERROR], ids=["429", "503"])
    async def test_openai_outage_on_one_search_leaves_that_lead_without_address(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
        fake_db: FakeFirestore, llm_fake: FakeOpenAI, llm_trouble: OpenAITrouble,
        web_pages: FakePages, error: tuple[int, str, str],
    ) -> None:
        """OpenAI keeps failing for Beta's search (rate limit or server error): Beta's search is
        tried 3 times, then Beta gets no address; in that one delivery Alpha's found address and
        lead 3 are emailed, and the file moves on.
        """
        alpha, beta = no_email(1, ALPHA), no_email(2, BETA)
        drive.files[FILE_ID] = source(alpha, beta, lead(3))
        llm_fake.answer(ALPHA, ALPHA_EMAIL, ALPHA_PAGE)
        web_pages.pages[ALPHA_PAGE] = page(ALPHA_EMAIL)
        llm_trouble.failing[BETA] = error

        response = await deliver(client, job)

        assert response.json() == {
            "status": "success", "data": {"file_id": FILE_ID, "sent": 2, "not_sent": 1},
        }
        assert llm_fake.searched(BETA) == 3
        assert requested(resend_api) == [ALPHA_EMAIL, "lead03@example.tn"]
        assert track_rows(drive) == [
            tracked(alpha, email=ALPHA_EMAIL), tracked(beta, sent=""), tracked(lead(3)),
        ]
        assert progress(fake_db) == ("completed", 4)

    async def test_openai_outage_passing_on_the_second_try_finds_the_address(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
        llm_fake: FakeOpenAI, llm_recovering: OpenAIRecovering, web_pages: FakePages,
    ) -> None:
        """OpenAI answers a rate limit once for Beta's search, then answers: Beta's address is
        found on the 2nd try and emailed.
        """
        drive.files[FILE_ID] = source(no_email(1, BETA))
        llm_fake.answer(BETA, BETA_EMAIL, BETA_PAGE)
        web_pages.pages[BETA_PAGE] = page(BETA_EMAIL)
        llm_recovering.failing[BETA] = RATE_LIMITED
        llm_recovering.times[BETA] = 1

        response = await deliver(client, job)

        assert response.json()["data"] == {"file_id": FILE_ID, "sent": 1, "not_sent": 0}
        assert llm_fake.searched(BETA) == 2
        assert requested(resend_api) == [BETA_EMAIL]

    async def test_invalid_output_after_its_correction_skips_that_lead_only(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
        llm_fake: FakeOpenAI, llm_trouble: OpenAITrouble,
    ) -> None:
        """OpenAI answers a text that is not the expected structured output, twice (the search,
        then one corrective call): that lead gets no email and is tracked with `email` empty; the
        batch goes on and the other lead is emailed.
        """
        alpha = no_email(1, ALPHA)
        drive.files[FILE_ID] = source(alpha, lead(2))
        llm_trouble.invalid = True

        response = await deliver(client, job)

        assert response.json() == {
            "status": "success", "data": {"file_id": FILE_ID, "sent": 1, "not_sent": 1},
        }
        assert len(llm_fake.calls) == 2
        assert requested(resend_api) == ["lead02@example.tn"]
        assert track_rows(drive) == [tracked(alpha, sent=""), tracked(lead(2))]


    @pytest.mark.parametrize("error", [INVALID_KEY, NO_CREDIT], ids=["401", "insufficient_quota"])
    async def test_openai_refusing_the_requests_stops_the_searches_not_the_batch(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
        fake_db: FakeFirestore, llm_fake: FakeOpenAI, llm_trouble: OpenAITrouble,
        error: tuple[int, str, str],
    ) -> None:
        """OpenAI refuses the searches (invalid key, or no credit left) with 12 leads to search:
        the searches not started yet are not made, the leads to search get no address, the leads
        with an email are emailed, every lead is tracked, the file moves on, and the admin gets
        one alert naming OpenAI, not Resend.
        """
        to_search = [no_email(n, f"Usine {n:02d}") for n in range(2, 14)]
        leads = [lead(1), *to_search, lead(14)]
        drive.files[FILE_ID] = source(*leads)
        llm_trouble.error = error

        response = await deliver(client, job)

        assert response.json() == {
            "status": "success", "data": {"file_id": FILE_ID, "sent": 2, "not_sent": 12},
        }
        assert (llm_fake.searched("Usine 12"), llm_fake.searched("Usine 13")) == (0, 0)
        assert requested(resend_api) == ["lead01@example.tn", "lead14@example.tn"]
        assert track_rows(drive) == [
            tracked(lead(1)), *[tracked(row, sent="") for row in to_search], tracked(lead(14)),
        ]
        assert progress(fake_db) == ("completed", 15)
        assert_one_ai_alert(resend_api, leads)

    @pytest.mark.parametrize("setting", ["OPENAI_API_KEY", "LLM_MODEL_MEDIUM"])
    async def test_missing_openai_setting_skips_the_searches_not_the_batch(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
        fake_db: FakeFirestore, llm_fake: FakeOpenAI, unset_setting: Callable[[str], None],
        setting: str,
    ) -> None:
        """The OpenAI key, or the MEDIUM model, is not configured: no call to OpenAI, the leads to
        search get no address, the leads with an email are emailed, the file moves on, and the
        admin gets one alert naming OpenAI, not Resend.
        """
        unset_setting(setting)
        leads = [lead(1), no_email(2, ALPHA), no_email(3, BETA), lead(4)]
        drive.files[FILE_ID] = source(*leads)

        response = await deliver(client, job)

        assert response.json() == {
            "status": "success", "data": {"file_id": FILE_ID, "sent": 2, "not_sent": 2},
        }
        assert llm_fake.calls == []
        assert requested(resend_api) == ["lead01@example.tn", "lead04@example.tn"]
        assert progress(fake_db) == ("completed", 5)
        assert_one_ai_alert(resend_api, leads)

    async def test_alert_that_cannot_be_sent_does_not_stop_the_batch(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
        fake_db: FakeFirestore, llm_trouble: OpenAITrouble,
    ) -> None:
        """OpenAI refuses the search and Resend refuses the alert to the admin: the batch still
        ends normally, the lead with an email is emailed and the file moves on.
        """
        drive.files[FILE_ID] = source(lead(1), no_email(2, ALPHA))
        llm_trouble.error = INVALID_KEY
        resend_api.refused.add(ADMIN)

        response = await deliver(client, job)

        assert response.json() == {
            "status": "success", "data": {"file_id": FILE_ID, "sent": 1, "not_sent": 1},
        }
        assert requested(resend_api) == ["lead01@example.tn"]
        assert len(alerts(resend_api)) == 1
        assert progress(fake_db) == ("completed", 3)

    async def test_batch_without_lead_to_search_runs_without_openai_settings(
        self, client: httpx.AsyncClient, job: Job, drive: FakeDrive, resend_api: FakeResend,
        fake_db: FakeFirestore, llm_fake: FakeOpenAI, unset_setting: Callable[[str], None],
    ) -> None:
        """No OpenAI key nor MEDIUM model configured, and no lead to search (emails filled, or no
        company name): the batch runs as usual and no alert is sent.
        """
        unset_setting("OPENAI_API_KEY")
        unset_setting("LLM_MODEL_MEDIUM")
        drive.files[FILE_ID] = source(lead(1), lead(2, email="", denomination=""), lead(3))

        response = await deliver(client, job)

        assert response.json() == {
            "status": "success", "data": {"file_id": FILE_ID, "sent": 2, "not_sent": 1},
        }
        assert llm_fake.calls == []
        assert requested(resend_api) == ["lead01@example.tn", "lead03@example.tn"]
        assert progress(fake_db) == ("completed", 4)
        assert alerts(resend_api) == []


class TestSourcePageSafety:
    """The real page fetcher on the page the AI cites. In each batch, Alpha cites the page under
    test and Beta cites a safe public page, so the batch is seen to go on.
    """

    @pytest.fixture(autouse=True)
    def two_leads(self, drive: FakeDrive, llm_fake: FakeOpenAI, real_web: FakeWeb) -> None:
        """Alpha and Beta lack an email; Beta's page is public and shows its address."""
        drive.files[FILE_ID] = source(no_email(1, ALPHA), no_email(2, BETA))
        llm_fake.answer(BETA, BETA_EMAIL, BETA_PAGE)
        real_web.hosts.update({"alpha.example": [PUBLIC_IP], "beta.example": [OTHER_PUBLIC_IP]})
        real_web.page(BETA_PAGE, page(BETA_EMAIL))

    @staticmethod
    def assert_alpha_not_kept(
        response: httpx.Response, resend_api: FakeResend, drive: FakeDrive
    ) -> None:
        """Alpha gets no email and keeps an empty `email`; Beta is emailed at its found address."""
        assert response.json()["data"] == {"file_id": FILE_ID, "sent": 1, "not_sent": 1}
        assert requested(resend_api) == [BETA_EMAIL]
        assert track_rows(drive) == [
            tracked(no_email(1, ALPHA), sent=""), tracked(no_email(2, BETA), email=BETA_EMAIL),
        ]

    async def test_public_page_showing_the_address_keeps_it(
        self, client: httpx.AsyncClient, job: Job, resend_api: FakeResend, drive: FakeDrive,
        llm_fake: FakeOpenAI, real_web: FakeWeb,
    ) -> None:
        """A cited page on a public address, served normally and showing the AI's address: the
        address is kept and emailed; each page is requested once, after its host was resolved.
        """
        llm_fake.answer(ALPHA, ALPHA_EMAIL, ALPHA_PAGE)
        real_web.page(ALPHA_PAGE, page(ALPHA_EMAIL))

        response = await deliver(client, job)

        assert response.json()["data"] == {"file_id": FILE_ID, "sent": 2, "not_sent": 0}
        assert requested(resend_api) == [ALPHA_EMAIL, BETA_EMAIL]
        assert sorted(real_web.requested) == [ALPHA_PAGE, BETA_PAGE]
        assert sorted(set(real_web.resolved)) == ["alpha.example", "beta.example"]

    @pytest.mark.parametrize(
        ("url", "addresses"),
        [
            ("ftp://alpha.example/contact", [PUBLIC_IP]),
            ("http://intranet.alpha.example/contact", ["10.0.0.12"]),
            ("http://localhost.alpha.example/contact", ["127.0.0.1"]),
            ("http://169.254.169.254/latest/meta-data/", []),
            ("https://mixed.alpha.example/contact", [PUBLIC_IP, "192.168.1.20"]),
        ],
        ids=["not-http", "private-ip", "loopback", "metadata-ip", "one-private-ip-among-public"],
    )
    async def test_unsafe_source_url_is_never_requested_and_keeps_no_address(
        self, client: httpx.AsyncClient, job: Job, resend_api: FakeResend, drive: FakeDrive,
        llm_fake: FakeOpenAI, real_web: FakeWeb, url: str, addresses: list[str],
    ) -> None:
        """The AI cites a page that is not http(s), or whose host is (or resolves to) a private,
        loopback or cloud metadata address: the page is never requested and the address is not
        kept, even though the page would show it; the batch goes on.
        """
        real_web.hosts[httpx.URL(url).host] = addresses
        real_web.page(url, page(ALPHA_EMAIL))
        llm_fake.answer(ALPHA, ALPHA_EMAIL, url)

        response = await deliver(client, job)

        assert url not in real_web.requested
        self.assert_alpha_not_kept(response, resend_api, drive)

    @pytest.mark.parametrize(
        "target",
        ["http://intranet.alpha.example/contact", "http://169.254.169.254/latest/meta-data/"],
        ids=["private-host", "metadata-ip"],
    )
    async def test_redirect_to_an_unsafe_address_is_not_followed(
        self, client: httpx.AsyncClient, job: Job, resend_api: FakeResend, drive: FakeDrive,
        llm_fake: FakeOpenAI, real_web: FakeWeb, target: str,
    ) -> None:
        """The cited public page redirects to a private or cloud metadata address: the redirect
        is not followed and the address is not kept; the batch goes on.
        """
        real_web.hosts["intranet.alpha.example"] = ["10.0.0.12"]
        real_web.redirect(ALPHA_PAGE, target)
        real_web.page(target, page(ALPHA_EMAIL))
        llm_fake.answer(ALPHA, ALPHA_EMAIL, ALPHA_PAGE)

        response = await deliver(client, job)

        assert ALPHA_PAGE in real_web.requested
        assert target not in real_web.requested
        self.assert_alpha_not_kept(response, resend_api, drive)

    async def test_more_than_three_redirects_keep_no_address(
        self, client: httpx.AsyncClient, job: Job, resend_api: FakeResend, drive: FakeDrive,
        llm_fake: FakeOpenAI, real_web: FakeWeb,
    ) -> None:
        """Beta's page is reached after 3 redirects (the most allowed) and its address is kept;
        Alpha's would need a 4th redirect: it is not followed and Alpha's address is not kept.
        """
        alpha_hops = [f"https://alpha.example/hop{n}" for n in range(1, 5)]
        beta_hops = [f"https://beta.example/hop{n}" for n in range(1, 4)]
        for chain, final in ((alpha_hops, ALPHA_PAGE), (beta_hops, BETA_PAGE)):
            for here, there in zip(chain, [*chain[1:], final], strict=True):
                real_web.redirect(here, there)
        real_web.page(ALPHA_PAGE, page(ALPHA_EMAIL))
        llm_fake.answer(ALPHA, ALPHA_EMAIL, alpha_hops[0])
        llm_fake.answer(BETA, BETA_EMAIL, beta_hops[0])

        response = await deliver(client, job)

        assert ALPHA_PAGE not in real_web.requested
        assert BETA_PAGE in real_web.requested
        self.assert_alpha_not_kept(response, resend_api, drive)

    async def test_page_over_two_megabytes_keeps_no_address(
        self, client: httpx.AsyncClient, job: Job, resend_api: FakeResend, drive: FakeDrive,
        llm_fake: FakeOpenAI, real_web: FakeWeb,
    ) -> None:
        """The cited page shows the address at its top but weighs more than 2 MB (sent without a
        length header): the address is not kept; the batch goes on.
        """
        real_web.big_page(ALPHA_PAGE, page(ALPHA_EMAIL), size=TWO_MB + 1024)
        llm_fake.answer(ALPHA, ALPHA_EMAIL, ALPHA_PAGE)

        response = await deliver(client, job)

        self.assert_alpha_not_kept(response, resend_api, drive)
