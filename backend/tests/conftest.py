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


from google.cloud import tasks_v2  # noqa: E402  (appended with the Cloud Tasks fake, slice 4a)

from tests.fakes import FakeCloudTasks  # noqa: E402

CLOUD_TASKS_SETTINGS = {
    "CLOUD_TASKS_LOCATION": "europe-west1",
    "CLOUD_TASKS_QUEUE": "prospection",
    "CLOUD_TASKS_SERVICE_URL": "https://leadops.example.run.app",
    "CLOUD_TASKS_SERVICE_ACCOUNT": "tasks@test-project.iam.gserviceaccount.com",
}


@pytest.fixture(autouse=True)
def cloud_tasks(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCloudTasks]:
    """Cloud Tasks configured, and faked at the SDK client the wrapper builds (sync and async)."""
    fake = FakeCloudTasks()
    real_sync_client = tasks_v2.CloudTasksClient

    class FakeAsyncClient:
        async def create_task(self, *, parent: str, task: tasks_v2.Task, **kwargs: Any) -> tasks_v2.Task:
            return fake.create(task)

    class FakeSyncClient:
        queue_path = staticmethod(real_sync_client.queue_path)

        def create_task(self, *, parent: str, task: tasks_v2.Task, **kwargs: Any) -> tasks_v2.Task:
            return fake.create(task)

    monkeypatch.setattr(tasks_v2, "CloudTasksAsyncClient", FakeAsyncClient)
    monkeypatch.setattr(tasks_v2, "CloudTasksClient", FakeSyncClient)
    for name, value in CLOUD_TASKS_SETTINGS.items():
        monkeypatch.setenv(name, value)
    caches = [get_settings, gcp.get_cloud_tasks_client, gcp.get_async_cloud_tasks_client]
    for getter in caches:
        getter.cache_clear()
    yield fake
    for getter in caches:
        getter.cache_clear()


import sys  # noqa: E402  (appended with the fixed clock, gate.code 4a D3)
from datetime import UTC, datetime, timedelta, timezone  # noqa: E402

# Wednesday 2026-12-09 at 10:00 in Tunis (UTC+1): a working day, far from midnight.
FIXED_NOW = datetime(2026, 12, 9, 10, 0, tzinfo=timezone(timedelta(hours=1))).astimezone(UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """Every test runs on Wednesday 2026-12-09 10:00 Tunis, whatever the real day: `now` is
    replaced in app.core.clock and in every loaded `app.*` module that imported it. A test that
    sets another moment (e.g. the `now` fixture of the daily file) replaces it again after this.
    """
    # Imported by module path: the name `app` of this file is the FastAPI app.
    real_now = importlib.import_module("app.core.clock").now

    def fixed_now() -> datetime:
        return FIXED_NOW

    for module in [m for name, m in list(sys.modules.items()) if name.split(".")[0] == "app"]:
        if getattr(module, "now", None) is real_now:
            monkeypatch.setattr(module, "now", fixed_now)
    return FIXED_NOW


import openai  # noqa: E402  (appended with the LLM and page fakes, slice 5a)

from tests.fakes import FakeOpenAI, FakePages  # noqa: E402

LLM_SETTINGS = {
    "OPENAI_API_KEY": "sk-test-fake-key",
    "LLM_MODEL_SMALL": "test-model-small",
    "LLM_MODEL_MEDIUM": "test-model-medium",
    "LLM_MODEL_LARGE": "test-model-large",
    "LLM_TIMEOUT": "30",
}
_REAL_ASYNC_OPENAI = openai.AsyncOpenAI


def _clear_llm_caches() -> None:
    """Forget the settings and the cached LLM clients (`app.llm`, once it exists)."""
    get_settings.cache_clear()
    if importlib.util.find_spec("app.llm") is not None:
        module = importlib.import_module("app.llm")
        for name in ("get_job_llm_client", "get_endpoint_llm_client"):
            getter = getattr(module, name, None)
            if hasattr(getter, "cache_clear"):
                getter.cache_clear()


@pytest.fixture(autouse=True)
def llm_fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeOpenAI]:
    """OpenAI configured with fake settings and faked below the SDK: every `AsyncOpenAI` built by
    the app (as seen from app.llm.client, or `openai.AsyncOpenAI`) is the real SDK client on an
    in-memory transport. By default the AI finds nothing (null answer), so a row without email
    in any suite gets no email, as before slice 5.
    """
    fake = FakeOpenAI()

    def async_openai(*args: Any, **kwargs: Any) -> openai.AsyncOpenAI:
        fake.clients.append({k: kwargs.get(k) for k in ("max_retries", "timeout")})
        kwargs["http_client"] = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
        return _REAL_ASYNC_OPENAI(*args, **kwargs)

    for name, value in LLM_SETTINGS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(openai, "AsyncOpenAI", async_openai)
    if importlib.util.find_spec("app.llm") is not None:
        if importlib.util.find_spec("app.llm.client") is not None:
            client_module = importlib.import_module("app.llm.client")
            monkeypatch.setattr(client_module, "AsyncOpenAI", async_openai, raising=False)
    _clear_llm_caches()
    yield fake
    _clear_llm_caches()


@pytest.fixture(autouse=True)
def web_pages(monkeypatch: pytest.MonkeyPatch) -> FakePages:
    """The page fetcher of app.core.web_page (once it exists) replaced by in-memory pages: its
    getter `get_page_fetcher` is replaced there and in every loaded `app.*` module that imported
    it. No page is known by default: a fetch answers None.
    """
    fake = FakePages()
    if importlib.util.find_spec("app.core.web_page") is None:
        return fake
    real_getter = importlib.import_module("app.core.web_page").get_page_fetcher

    def get_page_fetcher() -> FakePages:
        return fake

    for module in [m for name, m in list(sys.modules.items()) if name.split(".")[0] == "app"]:
        if getattr(module, "get_page_fetcher", None) is real_getter:
            monkeypatch.setattr(module, "get_page_fetcher", get_page_fetcher)
    return fake


from tests.fakes import FakeWeb, OpenAITrouble  # noqa: E402  (appended with the real page fetcher, slice 5b)

# The real getter of the page fetcher, read before any test replaces it (`web_pages`).
_REAL_GET_PAGE_FETCHER = (
    importlib.import_module("app.core.web_page").get_page_fetcher
    if importlib.util.find_spec("app.core.web_page") is not None
    else None
)


@pytest.fixture
def llm_trouble(monkeypatch: pytest.MonkeyPatch, llm_fake: FakeOpenAI) -> OpenAITrouble:
    """OpenAI answers errors or invalid outputs when told so (tests/fakes.py OpenAITrouble);
    otherwise it answers as `llm_fake`, which still records every request.
    """
    trouble = OpenAITrouble(llm_fake)
    monkeypatch.setattr(llm_fake, "handle", trouble.handle)
    return trouble


@pytest.fixture
def real_web(monkeypatch: pytest.MonkeyPatch, web_pages: FakePages) -> FakeWeb:
    """The real page fetcher of app.core.web_page in place of `web_pages`, on a fake web: its
    getter `get_page_fetcher` is put back wherever `web_pages` replaced it; host names resolve
    through `FakeWeb.resolve`, installed as `app.core.web_page.resolve`; every request sent through
    httpx's default transport (async or sync) is answered by `FakeWeb.serve`. No real network.
    """
    web = FakeWeb()
    module = importlib.import_module("app.core.web_page")
    for loaded in [m for name, m in list(sys.modules.items()) if name.split(".")[0] == "app"]:
        getter = getattr(loaded, "get_page_fetcher", None)
        if callable(getter) and getter is not _REAL_GET_PAGE_FETCHER and getter() is web_pages:
            monkeypatch.setattr(loaded, "get_page_fetcher", _REAL_GET_PAGE_FETCHER)
    monkeypatch.setattr(module, "resolve", web.resolve, raising=False)

    async def handle_async_request(transport: Any, request: httpx.Request) -> httpx.Response:
        return web.serve(request)

    def handle_request(transport: Any, request: httpx.Request) -> httpx.Response:
        return web.serve(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async_request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    return web


from tests.fakes import OpenAIRecovering  # noqa: E402  (appended with the AI errors rule, slice 5b)


@pytest.fixture
def llm_recovering(monkeypatch: pytest.MonkeyPatch, llm_fake: FakeOpenAI) -> OpenAIRecovering:
    """OpenAI answers a company's error a set number of times, then normally
    (tests/fakes.py OpenAIRecovering); `llm_fake` still records every request.
    """
    recovering = OpenAIRecovering(llm_fake)
    monkeypatch.setattr(llm_fake, "handle", recovering.handle)
    return recovering
