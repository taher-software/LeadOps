"""Shared fixtures: settings, fake Firestore and Pub/Sub, no network, HTTP client of the app."""

import importlib
import importlib.util
import socket
import time
from asyncio import base_events, futures
from collections.abc import AsyncIterator, Iterator
from collections.abc import Callable
from typing import Any

import google_auth_httplib2
import httpx
import pytest
import requests
import resend
from google.cloud import firestore, pubsub_v1

from app import gcp
from app.core.config import Settings, get_settings
from app.main import app
from tests.fakes import FakeClient, FakeFirestore, PublishSpy
from tests.fakes import FakeDrive
from tests.fakes import FakeResend


@pytest.fixture(autouse=True)
def settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Required settings come from here only: the developer's .env file is never read."""
    caches = [
        get_settings,
        gcp.get_firestore_client,
        gcp.get_async_firestore_client,
        gcp.get_pubsub_client,
        gcp.get_async_pubsub_client,
        gcp.get_drive_client,
        gcp.get_async_drive_client,
    ]
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("PUBSUB_JOBS_TOPIC", "jobs")
    monkeypatch.setenv("DRIVE_CLIENT_ID", "drive-client")
    monkeypatch.setenv("DRIVE_CLIENT_SECRET", "drive-secret")
    monkeypatch.setenv("DRIVE_REFRESH_TOKEN", "drive-token")
    for getter in caches:
        getter.cache_clear()
    yield
    for getter in caches:
        getter.cache_clear()


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("real network access")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture(autouse=True)
def fake_db(monkeypatch: pytest.MonkeyPatch) -> FakeFirestore:
    store = FakeFirestore()
    monkeypatch.setattr(firestore, "Client", lambda: FakeClient(store, is_async=False))
    monkeypatch.setattr(firestore, "AsyncClient", lambda: FakeClient(store, is_async=True))
    return store


@pytest.fixture(autouse=True)
def publish_spy(monkeypatch: pytest.MonkeyPatch) -> PublishSpy:
    spy = PublishSpy()

    class FakePublisher:
        topic_path = staticmethod(PublishSpy.topic_path)
        publish = staticmethod(spy.publish)

    monkeypatch.setattr(pubsub_v1, "PublisherClient", FakePublisher)
    return spy


@pytest.fixture(autouse=True)
def drive(monkeypatch: pytest.MonkeyPatch) -> FakeDrive:
    """Faked below the real Google SDK, which builds the requests and raises its own errors."""
    fake = FakeDrive()
    monkeypatch.setattr(google_auth_httplib2, "AuthorizedHttp", fake.connect)
    return fake


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry waits last zero second. Set in the event loop, so any import of the sleep is covered.

    Only the timer of `asyncio.sleep` is shortened: timeouts keep their real duration.
    """
    call_later = base_events.BaseEventLoop.call_later

    def at_once(loop: Any, delay: float, callback: Any, *args: Any, **kwargs: Any) -> Any:
        is_sleep = callback is futures._set_result_unless_cancelled
        return call_later(loop, 0 if is_sleep else delay, callback, *args, **kwargs)

    monkeypatch.setattr(base_events.BaseEventLoop, "call_later", at_once)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client of the app; an unhandled error is answered 500, as in production."""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


EMAIL_SETTINGS = {
    "RESEND_API_KEY": "re_test_key",
    "RESEND_FROM": "Azibodin <hello@azibodin.example>",
    "NEWSLETTER_BASE_URL": "https://newsletter.azibodin.example",
    "NEWSLETTER_SECRET_KEY": "test-newsletter-secret",
}


def _clear_email_caches() -> None:
    """Forget the settings and the cached email sender (`app.email`, once it exists)."""
    get_settings.cache_clear()
    if importlib.util.find_spec("app.email") is not None:
        importlib.import_module("app.email").get_email_sender.cache_clear()


@pytest.fixture(autouse=True)
def email_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    """Fake email settings; the SDK starts with no API key, so the app must give its own."""
    for name, value in EMAIL_SETTINGS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(resend, "api_key", None)
    _clear_email_caches()
    yield dict(EMAIL_SETTINGS)
    _clear_email_caches()


@pytest.fixture
def unset_setting(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Remove one setting from the environment, as if it had never been configured."""

    def unset(name: str) -> None:
        monkeypatch.delenv(name)
        _clear_email_caches()

    return unset


@pytest.fixture(autouse=True)
def resend_api(monkeypatch: pytest.MonkeyPatch) -> FakeResend:
    """Faked below the real `resend` SDK, which builds the requests and raises its own errors."""
    fake = FakeResend()
    monkeypatch.setattr(requests.Session, "request", fake.request)
    return fake
