"""Technical tests: the email searches of a prospect_leads batch (concurrency cap, failures that
never stop the batch, the AI_CONFIG alert)."""

import asyncio
from typing import Any

import pytest


from app.async_jobs import prospect_leads as module
from app.async_jobs.agents import find_email
from app.async_jobs.agents.find_email import FindEmailInput, FindEmailOutput
from app.core.config import get_settings
from app.email import AlertReason
from app.globals.enum import JobType
from app.globals.job_message import JobMessage
from tests.fakes import FakeResend

JOB = JobMessage(job_type=JobType.PROSPECT_LEADS, payload={"file_id": "f"})


def lead(email: str = "", company: str = "Company") -> module.Lead:
    return {column: None for column in module.COLUMNS} | {"email": email, "denomination": company}


async def test_at_most_ten_searches_run_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    running = 0
    peak = 0
    rows: list[int] = []

    async def run(job_id: str, data: FindEmailInput) -> FindEmailOutput:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        rows.append(data.row)
        return FindEmailOutput(email=f"r{data.row}@x.tn" if data.row % 2 else None)

    monkeypatch.setattr(module.find_email, "run", run)
    batch = [lead() for _ in range(25)] + [lead(email="a@b.tn"), lead(company=" ")]

    found = await module._search_missing_emails(JOB, batch, 11, "f")

    assert peak == module.MAX_CONCURRENT_SEARCHES
    assert sorted(rows) == list(range(11, 36))
    assert found == {p: f"r{11 + p}@x.tn" for p in range(25) if (11 + p) % 2}


@pytest.fixture
def sent_alerts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The admin alerts the searches send (instead of the email sender)."""
    sent: list[dict[str, Any]] = []

    async def send_admin_alert(**kwargs: Any) -> None:
        sent.append(kwargs)

    monkeypatch.setattr(module, "send_admin_alert", send_admin_alert)
    return sent


async def test_a_transient_failure_leaves_that_lead_without_address_only(
    monkeypatch: pytest.MonkeyPatch, sent_alerts: list[dict[str, Any]]
) -> None:
    """Rows 2 and 3 fail (OpenAI outage): rows 1, 4, 5 are searched and kept."""

    async def run(job_id: str, data: FindEmailInput) -> FindEmailOutput:
        if data.row in (2, 3):
            raise find_email.SearchFailed("rate limit")
        await asyncio.sleep(0.01)
        return FindEmailOutput(email=f"r{data.row}@x.tn")

    monkeypatch.setattr(module.find_email, "run", run)

    found = await module._search_missing_emails(JOB, [lead() for _ in range(5)], 1, "f")

    assert found == {0: "r1@x.tn", 3: "r4@x.tn", 4: "r5@x.tn"}
    assert sent_alerts == []


async def test_a_refusal_skips_the_waiting_searches_and_sends_one_alert(
    monkeypatch: pytest.MonkeyPatch, sent_alerts: list[dict[str, Any]]
) -> None:
    """25 rows, rows 3 and 5 refused while 10 are running: the 8 others end and keep their
    address, no other search starts, one AI_CONFIG alert for the file.
    """
    started: list[int] = []

    async def run(job_id: str, data: FindEmailInput) -> FindEmailOutput:
        started.append(data.row)
        if data.row in (3, 5):
            await asyncio.sleep(0.005)  # The 10 slots are taken when it fails.
            raise find_email.SearchRefused("refused")
        await asyncio.sleep(0.02)
        return FindEmailOutput(email=f"r{data.row}@x.tn")

    monkeypatch.setattr(module.find_email, "run", run)

    found = await module._search_missing_emails(JOB, [lead() for _ in range(25)], 1, "f")

    assert sorted(started) == list(range(1, 11))
    assert found == {p: f"r{p + 1}@x.tn" for p in range(10) if p + 1 not in (3, 5)}
    assert sent_alerts == [
        {"file_id": "f", "reason": AlertReason.AI_CONFIG, "job_id": JOB.job_id, "detail": "refused"}
    ]


async def test_a_failed_alert_never_raises(
    monkeypatch: pytest.MonkeyPatch, email_settings: dict[str, str], resend_api: FakeResend
) -> None:
    """The real alert, refused by the provider: the searches still answer."""

    async def run(job_id: str, data: FindEmailInput) -> FindEmailOutput:
        raise find_email.SearchRefused("refused")

    monkeypatch.setattr(module.find_email, "run", run)
    monkeypatch.setenv("ADMIN_EMAIL", "admin@x.tn")
    get_settings.cache_clear()
    resend_api.refused.add("admin@x.tn")

    assert await module._search_missing_emails(JOB, [lead()], 1, "f") == {}
    assert [call["to"] for call in resend_api.calls] == ["admin@x.tn"]


async def test_a_non_ai_error_propagates_once_the_running_searches_end(
    monkeypatch: pytest.MonkeyPatch, sent_alerts: list[dict[str, Any]]
) -> None:
    """25 rows, row 3 hits a Firestore-like error while 10 are running: the 9 others end (their
    checkpoints kept), no other starts, the error is raised (the job retries), no alert.
    """
    started: list[int] = []
    ended: list[int] = []

    async def run(job_id: str, data: FindEmailInput) -> FindEmailOutput:
        started.append(data.row)
        if data.row == 3:
            await asyncio.sleep(0.005)  # The 10 slots are taken when it fails.
            raise RuntimeError("checkpoint write failed")
        await asyncio.sleep(0.02)
        ended.append(data.row)
        return FindEmailOutput(email=None)

    monkeypatch.setattr(module.find_email, "run", run)

    with pytest.raises(RuntimeError):
        await module._search_missing_emails(JOB, [lead() for _ in range(25)], 1, "f")
    assert sorted(started) == list(range(1, 11))
    assert sorted(ended) == [1, 2, *range(4, 11)]
    assert sent_alerts == []
