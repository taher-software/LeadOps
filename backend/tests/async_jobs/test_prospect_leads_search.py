"""Technical tests: the email searches of a prospect_leads batch (concurrency cap, errors)."""

import asyncio

import pytest

from app.async_jobs import prospect_leads as module
from app.async_jobs.agents.find_email import FindEmailInput, FindEmailOutput
from app.globals.enum import JobType
from app.globals.error import FunctionalJobError
from app.globals.job_message import JobMessage
from app.llm import LLMTransientError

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

    found = await module._search_missing_emails(JOB, batch, first=11)

    assert peak == module.MAX_CONCURRENT_SEARCHES
    assert sorted(rows) == list(range(11, 36))
    assert found == {p: f"r{11 + p}@x.tn" for p in range(25) if (11 + p) % 2}


async def test_an_error_is_raised_once_every_running_search_has_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ended: list[int] = []

    async def run(job_id: str, data: FindEmailInput) -> FindEmailOutput:
        if data.row == 2:
            await asyncio.sleep(0.01)  # Fails after row 3, but comes first in the file.
            raise LLMTransientError("rate limit")
        if data.row == 3:
            await asyncio.sleep(0.005)  # All the searches are running when it fails.
            raise FunctionalJobError("refused")
        await asyncio.sleep(0.02)
        ended.append(data.row)
        return FindEmailOutput(email=None)

    monkeypatch.setattr(module.find_email, "run", run)

    with pytest.raises(LLMTransientError):
        await module._search_missing_emails(JOB, [lead() for _ in range(5)], first=1)
    assert sorted(ended) == [1, 4, 5]


async def test_searches_still_waiting_do_not_start_once_one_has_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """25 rows, the third search fails while 10 are running: the 9 others end, no other starts."""
    started: list[int] = []
    ended: list[int] = []

    async def run(job_id: str, data: FindEmailInput) -> FindEmailOutput:
        started.append(data.row)
        if data.row == 3:
            await asyncio.sleep(0.005)  # The 10 slots are taken when it fails.
            raise LLMTransientError("rate limit")
        await asyncio.sleep(0.02)
        ended.append(data.row)
        return FindEmailOutput(email=None)

    monkeypatch.setattr(module.find_email, "run", run)

    with pytest.raises(LLMTransientError):
        await module._search_missing_emails(JOB, [lead() for _ in range(25)], first=1)
    assert sorted(started) == list(range(1, 11))
    assert sorted(ended) == [1, 2, *range(4, 11)]
