"""Shared fixtures: settings, fake Firestore and Pub/Sub, no network, HTTP client of the app."""

import socket
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from google.cloud import firestore, pubsub_v1

from app import gcp
from app.core.config import Settings, get_settings
from app.main import app
from tests.fakes import FakeClient, FakeFirestore, PublishSpy


@pytest.fixture(autouse=True)
def settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Required settings come from here only: the developer's .env file is never read."""
    caches = [
        get_settings,
        gcp.get_firestore_client,
        gcp.get_async_firestore_client,
        gcp.get_pubsub_client,
        gcp.get_async_pubsub_client,
    ]
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("PUBSUB_JOBS_TOPIC", "jobs")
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


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client of the app; an unhandled error is answered 500, as in production."""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
