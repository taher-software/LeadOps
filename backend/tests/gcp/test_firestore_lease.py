"""Technical tests of FirestoreClient.acquire_lease / release_lease, against the fake Firestore
(transactions driven by the SDK's own decorators), in sync and async mode."""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.gcp import FirestoreClient
from tests.fakes import FakeClient, FakeFirestore, FakeTransaction

NOW = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)
PATH = "leases/prospection"


def lease(holder: str, expires_at: Any) -> dict[str, Any]:
    return {"holder": holder, "expires_at": expires_at, "created_at": "2026-12-09T08:45:00Z"}


def iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


async def call(is_async: bool, store: FakeFirestore, method: str, *args: Any, **kwargs: Any) -> Any:
    db = FirestoreClient(is_async=is_async, client=FakeClient(store, is_async=is_async))  # type: ignore[arg-type]
    result = getattr(db, method)(*args, **kwargs)
    return await result if is_async else result


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def is_async(request: pytest.FixtureRequest) -> bool:
    return request.param


async def test_absent_lease_is_created(is_async: bool, fake_db: FakeFirestore) -> None:
    data = lease("job-1", iso(NOW + timedelta(minutes=15)))

    assert await call(is_async, fake_db, "acquire_lease", "leases", "prospection", data, now=NOW)
    assert fake_db.get(PATH) == data


@pytest.mark.parametrize(
    "expires_at",
    [iso(NOW), iso(NOW - timedelta(seconds=1)), NOW - timedelta(minutes=1), "not a date", None],
    ids=["at-now", "before-now", "datetime", "unreadable", "missing"],
)
async def test_expired_or_unreadable_lease_is_taken_over(
    is_async: bool, fake_db: FakeFirestore, expires_at: Any
) -> None:
    fake_db.documents[PATH] = lease("crashed", expires_at)
    data = lease("job-1", iso(NOW + timedelta(minutes=15)))

    assert await call(is_async, fake_db, "acquire_lease", "leases", "prospection", data, now=NOW)
    assert fake_db.get(PATH) == data


async def test_lease_held_by_another_is_refused(is_async: bool, fake_db: FakeFirestore) -> None:
    held = lease("other", iso(NOW + timedelta(seconds=1)))
    fake_db.documents[PATH] = dict(held)

    taken = await call(
        is_async, fake_db, "acquire_lease", "leases", "prospection",
        lease("job-1", iso(NOW + timedelta(minutes=15))), now=NOW,
    )

    assert taken is False
    assert fake_db.get(PATH) == held


async def test_same_holder_is_refused_unless_reentrant(
    is_async: bool, fake_db: FakeFirestore
) -> None:
    held = lease("job-1", iso(NOW + timedelta(minutes=5)))
    fake_db.documents[PATH] = dict(held)
    data = lease("job-1", iso(NOW + timedelta(minutes=15)))

    assert not await call(is_async, fake_db, "acquire_lease", "leases", "prospection", data, now=NOW)
    assert fake_db.get(PATH) == held
    assert await call(
        is_async, fake_db, "acquire_lease", "leases", "prospection", data, now=NOW, reentrant=True
    )
    assert fake_db.get(PATH) == data


async def test_reentrant_still_refuses_another_holder(is_async: bool, fake_db: FakeFirestore) -> None:
    held = lease("other", iso(NOW + timedelta(minutes=5)))
    fake_db.documents[PATH] = dict(held)

    taken = await call(
        is_async, fake_db, "acquire_lease", "leases", "prospection",
        lease("job-1", iso(NOW + timedelta(minutes=15))), now=NOW, reentrant=True,
    )

    assert taken is False
    assert fake_db.get(PATH) == held


async def test_release_deletes_only_the_holders_lease(is_async: bool, fake_db: FakeFirestore) -> None:
    fake_db.documents[PATH] = lease("other", iso(NOW))

    assert not await call(is_async, fake_db, "release_lease", "leases", "prospection", holder="job-1")
    assert fake_db.get(PATH) is not None
    assert await call(is_async, fake_db, "release_lease", "leases", "prospection", holder="other")
    assert fake_db.get(PATH) is None
    assert not await call(is_async, fake_db, "release_lease", "leases", "prospection", holder="other")


@pytest.mark.parametrize(
    ("data", "now"),
    [
        ({"expires_at": iso(NOW)}, NOW),
        ({"holder": "job-1", "expires_at": "tomorrow"}, NOW),
        ({"holder": "job-1", "expires_at": iso(NOW)}, NOW.replace(tzinfo=None)),
    ],
    ids=["no-holder", "bad-expiry", "naive-now"],
)
async def test_invalid_arguments_raise_value_error(
    is_async: bool, fake_db: FakeFirestore, data: dict[str, Any], now: datetime
) -> None:
    with pytest.raises(ValueError):
        await call(is_async, fake_db, "acquire_lease", "leases", "prospection", data, now=now)
    assert fake_db.get(PATH) is None


async def test_lease_taken_meanwhile_aborts_and_the_retry_refuses(
    is_async: bool, fake_db: FakeFirestore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another holder writes the lease between our read and our commit: the commit is aborted,
    the SDK runs the steps again, which now see the other holder and refuse."""
    held = lease("other", iso(NOW + timedelta(minutes=15)))
    read = FakeTransaction._read

    def read_then_lose_the_race(self: FakeTransaction, path: str) -> Any:
        snapshot = read(self, path)
        if path not in fake_db.documents:
            fake_db.documents[path] = dict(held)
        return snapshot

    monkeypatch.setattr(FakeTransaction, "_read", read_then_lose_the_race)

    taken = await call(
        is_async, fake_db, "acquire_lease", "leases", "prospection",
        lease("job-1", iso(NOW + timedelta(minutes=15))), now=NOW,
    )

    assert taken is False
    assert fake_db.get(PATH) == held


async def test_contention_on_every_attempt_is_logged_as_transient_and_raised(
    is_async: bool, fake_db: FakeFirestore, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every commit is aborted (another writer changes the lease each time): the SDK gives up with
    a ValueError, which is logged as a transient warning, without data, and raised."""
    read = FakeTransaction._read
    writes = iter(range(1000))

    def read_then_someone_writes(self: FakeTransaction, path: str) -> Any:
        snapshot = read(self, path)
        fake_db.documents[path] = lease("other", iso(NOW - timedelta(minutes=next(writes) + 1)))
        return snapshot

    monkeypatch.setattr(FakeTransaction, "_read", read_then_someone_writes)

    with caplog.at_level(logging.WARNING, logger="app.gcp.firestore"), pytest.raises(ValueError):
        await call(
            is_async, fake_db, "acquire_lease", "leases", "prospection",
            lease("job-secret", iso(NOW + timedelta(minutes=15))), now=NOW,
        )

    warnings = [r for r in caplog.records if "aborted by contention" in r.message]
    assert [r.levelno for r in warnings] == [logging.WARNING]
    assert "job-secret" not in caplog.text


async def test_invalid_arguments_are_not_logged_as_contention(
    is_async: bool, fake_db: FakeFirestore, caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="app.gcp.firestore"), pytest.raises(ValueError):
        await call(
            is_async, fake_db, "acquire_lease", "leases", "prospection",
            {"expires_at": iso(NOW)}, now=NOW,
        )

    assert "contention" not in caplog.text
