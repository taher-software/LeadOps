"""
leads-prospection, slice 1: POST /leads/prospection launches the prospection of one Drive file.

Covers app/routers/leads and the launch rules of the contract. Not covered (C items): two
simultaneous relaunches, damaged documents, Firestore outages, age of a running launch.
"""

import httpx

from tests.fakes import FakeFirestore, PublishSpy

FILE_ID = "1AbC_drive-file"


async def launch(client: httpx.AsyncClient, file_id: str = FILE_ID) -> httpx.Response:
    return await client.post("/leads/prospection", json={"file_id": file_id})


async def test_first_launch_publishes_one_job(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy
) -> None:
    """Launching a file registers it as running and hands exactly one job to the worker."""
    response = await launch(client)

    assert response.status_code == 202
    [job] = publish_spy.messages
    assert (job["job_type"], job["payload"]) == ("prospect_leads", {"file_id": FILE_ID})
    assert response.json() == {
        "status": "success",
        "data": {"file_id": FILE_ID, "job_id": job["job_id"]},
    }
    stored = fake_db.get(f"raw_leads/{FILE_ID}")
    assert stored.keys() == {"file_id", "index", "status", "created_at", "updated_at"}
    assert (stored["file_id"], stored["index"], stored["status"]) == (FILE_ID, 1, "running")


async def test_second_launch_returns_409(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy
) -> None:
    """A file already launched is refused, so that its leads are not prospected twice."""
    await launch(client)
    before = fake_db.get(f"raw_leads/{FILE_ID}")

    response = await launch(client)

    assert response.status_code == 409
    assert len(publish_spy.messages) == 1
    assert fake_db.get(f"raw_leads/{FILE_ID}") == before


async def test_failed_publish_marks_the_file_failed(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy
) -> None:
    """When the job cannot be published, the caller gets an error and the file is marked failed."""
    publish_spy.down = True

    response = await launch(client)

    assert response.status_code == 500
    assert fake_db.get(f"raw_leads/{FILE_ID}")["status"] == "failed"


async def test_failed_file_can_be_launched_again(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy
) -> None:
    """A file whose launch failed can be launched again at once, from the same position."""
    publish_spy.down = True
    await launch(client)
    publish_spy.down = False

    response = await launch(client)

    assert response.status_code == 202
    [job] = publish_spy.messages
    assert job["payload"] == {"file_id": FILE_ID}
    assert response.json()["data"] == {"file_id": FILE_ID, "job_id": job["job_id"]}
    stored = fake_db.get(f"raw_leads/{FILE_ID}")
    assert (stored["index"], stored["status"]) == (1, "running")


async def test_invalid_file_id_returns_422(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy
) -> None:
    """A malformed file id is refused, and nothing is stored or published."""
    response = await launch(client, file_id="folder/file")

    assert response.status_code == 422
    assert fake_db.documents == {}
    assert publish_spy.messages == []


async def test_two_files_are_launched_independently(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy
) -> None:
    """Launching one file does not prevent launching another one."""
    await launch(client, "first-file")

    response = await launch(client, "second-file")

    assert response.status_code == 202
    assert [job["payload"]["file_id"] for job in publish_spy.messages] == ["first-file", "second-file"]
    assert fake_db.documents.keys() == {"raw_leads/first-file", "raw_leads/second-file"}


PAST = "2026-01-05T09:00:00Z"


def store_file(fake_db: FakeFirestore, status: str) -> dict:
    """Store a file launched in the past, whose prospection reached row 51."""
    document = {
        "file_id": FILE_ID,
        "index": 51,
        "status": status,
        "created_at": PAST,
        "updated_at": PAST,
    }
    fake_db.documents[f"raw_leads/{FILE_ID}"] = dict(document)
    return document


async def test_relaunch_resumes_where_the_file_stopped(
    client: httpx.AsyncClient, fake_db: FakeFirestore
) -> None:
    """A failed file relaunched after 50 rows resumes at row 51 and keeps its first launch date."""
    store_file(fake_db, status="failed")

    response = await launch(client)

    assert response.status_code == 202
    stored = fake_db.get(f"raw_leads/{FILE_ID}")
    assert (stored["status"], stored["index"]) == ("running", 51)
    assert stored["created_at"] == PAST
    assert stored["updated_at"] > PAST


async def test_relaunch_publishes_a_new_job_id(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy
) -> None:
    """A relaunch is a new job, so the worker does not skip it as already done."""
    await launch(client)
    fake_db.documents[f"raw_leads/{FILE_ID}"]["status"] = "failed"

    response = await launch(client)

    assert response.status_code == 202
    first, second = publish_spy.messages
    assert first["job_id"] != second["job_id"]


async def test_completed_file_returns_409(
    client: httpx.AsyncClient, fake_db: FakeFirestore, publish_spy: PublishSpy
) -> None:
    """A file prospected to its end is refused: nothing is published and nothing changes."""
    before = store_file(fake_db, status="completed")

    response = await launch(client)

    assert response.status_code == 409
    assert publish_spy.messages == []
    assert fake_db.get(f"raw_leads/{FILE_ID}") == before
