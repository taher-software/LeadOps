"""Technical tests: the prospect_leads batch spaces its Resend calls (EMAIL_SEND_INTERVAL_SECONDS)."""

import asyncio
import base64
import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from app.async_jobs import prospect_leads as module
from app.core.config import Settings, get_settings
from tests.fakes import FakeDrive, FakeResend, PublishSpy

FILE_ID = "1AbC_drive-file"


def leads_csv(*emails: str) -> bytes:
    rows = ["denomination,email"] + [f"Company {n},{e}" for n, e in enumerate(emails, start=1)]
    return ("\n".join(rows) + "\n").encode()


async def run_batch(
    client: httpx.AsyncClient, publish_spy: PublishSpy, monkeypatch: pytest.MonkeyPatch,
    resend_api: FakeResend,
) -> list[tuple[float, int]]:
    """Launch the file, deliver the job; return each pause as (delay, Resend calls before it)."""
    pauses: list[tuple[float, int]] = []
    real_sleep = asyncio.sleep

    async def spy(delay: float, *args: Any, **kwargs: Any) -> Any:
        pauses.append((delay, len(resend_api.calls)))
        return await real_sleep(delay, *args, **kwargs)

    await client.post("/leads/prospection", json={"file_id": FILE_ID})
    [message] = publish_spy.messages
    monkeypatch.setattr(module.asyncio, "sleep", spy)
    data = base64.b64encode(json.dumps(message).encode()).decode()
    envelope = {
        "message": {"data": data, "messageId": "1", "publishTime": "2026-01-05T09:00:00Z"},
        "subscription": "projects/test-project/subscriptions/jobs",
    }
    response = await client.post("/pubsub_job", json=envelope)
    monkeypatch.setattr(module.asyncio, "sleep", real_sleep)
    assert response.status_code == 200
    return pauses


async def test_pause_only_between_two_send_calls(
    client: httpx.AsyncClient, publish_spy: PublishSpy, drive: FakeDrive, resend_api: FakeResend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid rows (no Resend call) add no pause; a refused address is a call, so it is paced."""
    drive.files[FILE_ID] = leads_csv(
        "bad", "a@example.tn", "", "b@example.tn", "refused@example.tn", "c@example.tn"
    )
    resend_api.refused.add("refused@example.tn")

    pauses = await run_batch(client, publish_spy, monkeypatch, resend_api)

    assert len(resend_api.calls) == 4
    assert pauses == [(0.6, 1), (0.6, 2), (0.6, 3)]


async def test_interval_comes_from_the_setting(
    client: httpx.AsyncClient, publish_spy: PublishSpy, drive: FakeDrive, resend_api: FakeResend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EMAIL_SEND_INTERVAL_SECONDS", "1.5")
    get_settings.cache_clear()
    drive.files[FILE_ID] = leads_csv("a@example.tn", "b@example.tn")

    pauses = await run_batch(client, publish_spy, monkeypatch, resend_api)

    assert pauses == [(1.5, 1)]


async def test_single_send_has_no_pause(
    client: httpx.AsyncClient, publish_spy: PublishSpy, drive: FakeDrive, resend_api: FakeResend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drive.files[FILE_ID] = leads_csv("bad", "a@example.tn", "also bad")

    pauses = await run_batch(client, publish_spy, monkeypatch, resend_api)

    assert len(resend_api.calls) == 1
    assert pauses == []


def test_negative_interval_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMAIL_SEND_INTERVAL_SECONDS", "-0.1")
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]
