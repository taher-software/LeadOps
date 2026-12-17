"""Technical tests of app.async_jobs.agents.find_email: verification of the AI address against its
source page, checkpoint, clear, and the placeholder page fetcher. OpenAI is faked below its SDK
(`llm_fake`), pages by `web_pages`."""

import json
import logging

import pytest

from app.async_jobs.agents import find_email
from app.async_jobs.agents.find_email import FindEmailInput, FindEmailOutput, addresses_in
from app.core.web_page import HttpxPageFetcher, get_page_fetcher
from tests.fakes import FakeFirestore, FakeOpenAI, FakePages

COMPANY = "Usine Alpha"
EMAIL = "direction@alpha.example"
PAGE = "https://annuaire.example/alpha"


def lead(row: int = 3, company: str = COMPANY) -> FindEmailInput:
    return FindEmailInput(
        row=row, company=company, activity="Textile", region=" ", website=None, contact="M. X"
    )


async def test_an_address_on_its_page_is_kept_normalized_and_checkpointed(
    llm_fake: FakeOpenAI, web_pages: FakePages, fake_db: FakeFirestore
) -> None:
    llm_fake.answer(COMPANY, "Direction@Alpha.example", PAGE)
    web_pages.pages[PAGE] = f'<a href="mailto:{EMAIL}">{EMAIL}</a>.'

    found = await find_email.run("job-1", lead())

    assert found == FindEmailOutput(email=EMAIL)
    assert fake_db.documents["llm_checkpoints/job-1:3"]["output"] == {"email": EMAIL}
    [call] = llm_fake.calls
    assert call["model"] == "test-model-medium" and call["tools"] == ["web_search"]
    assert call["max_output_tokens"] == find_email.MAX_OUTPUT_TOKENS
    sent = json.loads(json.loads(call["input"]))
    assert sent == {"company": COMPANY, "activity": "Textile", "contact": "M. X"}


async def test_a_checkpointed_row_makes_no_call_nor_fetch(
    llm_fake: FakeOpenAI, web_pages: FakePages
) -> None:
    llm_fake.answer(COMPANY, EMAIL, PAGE)
    web_pages.pages[PAGE] = EMAIL
    await find_email.run("job-1", lead())

    again = await find_email.run("job-1", lead())

    assert again.email == EMAIL
    assert len(llm_fake.calls) == 1 and web_pages.fetched == [PAGE]


@pytest.mark.parametrize("page", [
    f"sales.{EMAIL}", f"{EMAIL}x.com", "direction [at] alpha.example", None,
], ids=["longer_local", "longer_domain", "obfuscated", "not_fetched"])
async def test_an_address_not_written_as_such_on_its_page_is_not_kept(
    llm_fake: FakeOpenAI, web_pages: FakePages, fake_db: FakeFirestore, page: str | None
) -> None:
    llm_fake.answer(COMPANY, EMAIL, PAGE)
    if page is not None:
        web_pages.pages[PAGE] = page

    found = await find_email.run("job-1", lead())

    assert found.email is None
    assert fake_db.documents["llm_checkpoints/job-1:3"]["output"] == {"email": None}


@pytest.mark.parametrize("email,url", [
    (None, None), (EMAIL, None), (None, PAGE), ("direction@alpha", PAGE), ("a,b@x.example", PAGE),
])
async def test_a_null_or_invalid_answer_fetches_nothing(
    llm_fake: FakeOpenAI, web_pages: FakePages, email: str | None, url: str | None
) -> None:
    llm_fake.answer(COMPANY, email, url)
    web_pages.pages[PAGE] = "direction@alpha a,b@x.example"

    assert (await find_email.run("job-1", lead())).email is None
    assert web_pages.fetched == []


async def test_an_invalid_output_twice_gives_no_address_and_is_checkpointed(
    llm_fake: FakeOpenAI, fake_db: FakeFirestore
) -> None:
    llm_fake.answers[COMPANY] = {"email": 3}  # type: ignore[dict-item]  (fails the schema)

    found = await find_email.run("job-1", lead())

    assert found.email is None and len(llm_fake.calls) == 2
    assert "llm_checkpoints/job-1:3" in fake_db.documents


async def test_a_fetcher_that_raises_keeps_no_address(
    llm_fake: FakeOpenAI, web_pages: FakePages, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(url: str) -> str | None:
        raise RuntimeError("bug")

    monkeypatch.setattr(web_pages, "fetch", broken)
    llm_fake.answer(COMPANY, EMAIL, PAGE)

    assert (await find_email.run("job-1", lead())).email is None


async def test_logs_hold_no_row_value_address_or_url(
    llm_fake: FakeOpenAI, web_pages: FakePages, caplog: pytest.LogCaptureFixture
) -> None:
    llm_fake.answer(COMPANY, EMAIL, PAGE)
    web_pages.pages[PAGE] = EMAIL
    caplog.set_level(logging.DEBUG)

    await find_email.run("job-1", lead())

    logs = "\n".join(record.getMessage() + str(vars(record)) for record in caplog.records)
    for secret in (COMPANY, EMAIL, PAGE, "M. X", "Textile"):
        assert secret not in logs


async def test_clear_deletes_the_checkpoints_of_this_job_only(fake_db: FakeFirestore) -> None:
    for job_id in ("job-1", "job-2"):
        for row in (1, 2):
            await find_email.run(job_id, lead(row=row))

    await find_email.clear("job-1")

    assert sorted(fake_db.documents) == ["llm_checkpoints/job-2:1", "llm_checkpoints/job-2:2"]


def test_a_blank_company_is_refused() -> None:
    with pytest.raises(ValueError):
        FindEmailInput(row=1, company="  ")


def test_addresses_are_extracted_complete_and_normalized() -> None:
    text = "Ecrire à <b>Contact@X.tn</b>, 'info@y.example'. ou ventes@z.co.tn."

    assert addresses_in(text) == {"contact@x.tn", "info@y.example", "ventes@z.co.tn"}


def test_the_app_fetches_pages_over_http_with_the_guarded_fetcher() -> None:
    assert isinstance(get_page_fetcher(), HttpxPageFetcher)


def test_the_search_errors_are_exposed_without_app_llm() -> None:
    from app.async_jobs.agents import find_email
    from app.llm import LLMConfigError, LLMRequestError, LLMTransientError

    assert find_email.SearchFailed is LLMTransientError
    assert find_email.SearchRefused is LLMRequestError
    assert issubclass(LLMConfigError, find_email.SearchRefused)
