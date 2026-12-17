"""Technical tests of app.llm: the client's request, corrective call and error mapping, the
getters' retry setting, and the checkpoint helpers. OpenAI is answered below its SDK."""

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
from openai._client import AsyncOpenAI as RealAsyncOpenAI
import pytest
from pydantic import BaseModel, SecretStr

from app.llm import (
    LLMClient,
    LLMConfigError,
    LLMOutputError,
    LLMRequestError,
    LLMTransientError,
    ModelTier,
    clear_checkpoints,
    get_endpoint_llm_client,
    get_job_llm_client,
    read_checkpoint,
    write_checkpoint,
)
from tests.fakes import FakeFirestore, FakeOpenAI

SECRET_OUTPUT = "secret-output@example.tn"
SECRET_INPUT = "Secret Company Input"


class Answer(BaseModel):
    email: str | None
    source_url: str | None


def response_body(body: dict[str, Any], content: list[dict[str, Any]], **extra: Any) -> dict:
    """A Responses API answer holding one message with this content."""
    return {
        "id": "resp_1", "object": "response", "created_at": 1765270800, "status": "completed",
        "model": body["model"], "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
        "output": [{
            "type": "message", "id": "msg_1", "status": "completed", "role": "assistant",
            "content": content,
        }],
        "usage": {
            "input_tokens": 100, "input_tokens_details": {"cached_tokens": 40},
            "output_tokens": 20, "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 120,
        },
        **extra,
    }


def text(value: str) -> list[dict[str, Any]]:
    return [{"type": "output_text", "text": value, "annotations": []}]


VALID = json.dumps({"email": SECRET_OUTPUT, "source_url": "https://x.example/p"})


class Scripted:
    """An OpenAI transport answering the scripted replies in order and recording the bodies."""

    def __init__(self, *replies: Callable[[dict[str, Any]], httpx.Response]) -> None:
        self.replies, self.bodies = list(replies), []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        return self.replies.pop(0)(body)

    def client(self, max_retries: int = 0) -> LLMClient:
        sdk = RealAsyncOpenAI(
            api_key="sk-test", max_retries=max_retries,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.handle)),
        )
        models = {ModelTier.SMALL: "m-small", ModelTier.MEDIUM: "m-medium"}
        return LLMClient(SecretStr("sk-test"), models, max_retries=max_retries, timeout=5, client=sdk)


def answer(content: list[dict[str, Any]], **extra: Any) -> Callable[[dict], httpx.Response]:
    return lambda body: httpx.Response(200, json=response_body(body, content, **extra))


def status(code: int, error_code: str = "some_code") -> Callable[[dict], httpx.Response]:
    error = {"error": {"message": f"echo {SECRET_INPUT}", "type": "x", "code": error_code}}
    return lambda body: httpx.Response(code, json=error)


async def generate(client: LLMClient, web_search: bool = False) -> Any:
    return await client.generate(
        tier=ModelTier.MEDIUM, instructions="Find the address.", input=SECRET_INPUT,
        output_model=Answer, max_output_tokens=300, web_search=web_search,
    )


async def test_a_valid_answer_is_parsed_with_its_usage_and_the_request_is_bounded() -> None:
    scripted = Scripted(answer(text(VALID)))

    result = await generate(scripted.client(), web_search=True)

    assert result.output == Answer(email=SECRET_OUTPUT, source_url="https://x.example/p")
    assert (result.model, result.input_tokens, result.output_tokens, result.cached_tokens) == (
        "m-medium", 100, 20, 40,
    )
    [body] = scripted.bodies
    assert body["model"] == "m-medium" and body["max_output_tokens"] == 300
    assert body["tools"] == [{"type": "web_search"}] and body["store"] is False
    assert body["text"]["format"]["type"] == "json_schema"
    assert body["instructions"] == "Find the address." and body["input"] == SECRET_INPUT


async def test_no_tool_is_sent_without_web_search() -> None:
    scripted = Scripted(answer(text(VALID)))

    await generate(scripted.client())

    assert "tools" not in scripted.bodies[0]


@pytest.mark.parametrize("first", [
    answer(text("not json")),
    answer(text(json.dumps({"email": 3}))),
    answer([{"type": "refusal", "refusal": "no"}]),
    answer(text('{"email": "a'), status="incomplete",
           incomplete_details={"reason": "max_output_tokens"}),
], ids=["unparsable", "fails_model", "refusal", "incomplete"])
async def test_an_invalid_answer_gets_one_corrective_call(first: Any) -> None:
    scripted = Scripted(first, answer(text(VALID)))

    result = await generate(scripted.client())

    assert result.output.email == SECRET_OUTPUT
    assert len(scripted.bodies) == 2
    original, correction = scripted.bodies[1]["input"]
    assert original == {"role": "user", "content": SECRET_INPUT}
    assert "not a valid answer" in correction["content"]


async def test_two_invalid_answers_raise_an_output_error_without_content_in_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    invalid = json.dumps({"email": {"x": SECRET_OUTPUT}, "source_url": None})
    scripted = Scripted(answer(text(invalid)), answer(text(invalid)))
    caplog.set_level(logging.DEBUG)

    with pytest.raises(LLMOutputError) as raised:
        await generate(scripted.client())

    assert len(scripted.bodies) == 2
    assert SECRET_OUTPUT not in str(raised.value)
    logs = "\n".join(record.getMessage() + str(vars(record)) for record in caplog.records)
    assert SECRET_OUTPUT not in logs and SECRET_INPUT not in logs
    assert "Find the address." not in logs


@pytest.mark.parametrize("code", [408, 409, 429, 500, 502, 503])
async def test_retryable_statuses_raise_a_transient_error_after_one_request(code: int) -> None:
    scripted = Scripted(status(code))

    with pytest.raises(LLMTransientError) as raised:
        await generate(scripted.client())

    assert len(scripted.bodies) == 1
    assert str(code) in str(raised.value) and SECRET_INPUT not in str(raised.value)
    assert raised.value.__suppress_context__


@pytest.mark.parametrize("code", [400, 401, 403, 404, 422])
async def test_refused_requests_raise_a_request_error(code: int) -> None:
    scripted = Scripted(status(code))

    with pytest.raises(LLMRequestError) as raised:
        await generate(scripted.client())

    assert len(scripted.bodies) == 1
    assert str(code) in str(raised.value) and SECRET_INPUT not in str(raised.value)


async def test_a_429_for_an_exhausted_credit_is_a_request_error() -> None:
    scripted = Scripted(status(429, "insufficient_quota"))

    with pytest.raises(LLMRequestError) as raised:
        await generate(scripted.client())

    assert len(scripted.bodies) == 1
    assert "429" in str(raised.value) and "insufficient_quota" in str(raised.value)
    assert SECRET_INPUT not in str(raised.value)


@pytest.mark.usefixtures("no_waiting")
async def test_with_two_sdk_retries_a_rate_limit_is_tried_three_times() -> None:
    scripted = Scripted(status(429, "rate_limit_exceeded"), status(429, "rate_limit_exceeded"),
                        status(429, "rate_limit_exceeded"))

    with pytest.raises(LLMTransientError):
        await generate(scripted.client(max_retries=2))

    assert len(scripted.bodies) == 3


@pytest.mark.parametrize("error", [httpx.ConnectError("down"), httpx.ReadTimeout("slow")])
async def test_connection_errors_and_timeouts_are_transient(error: Exception) -> None:
    def fail(body: dict[str, Any]) -> httpx.Response:
        raise error

    scripted = Scripted(fail)

    with pytest.raises(LLMTransientError):
        await generate(scripted.client())


async def test_an_unset_tier_raises_a_config_error_before_any_request() -> None:
    scripted = Scripted()

    with pytest.raises(LLMConfigError, match="LLM_MODEL_LARGE"):
        await scripted.client().generate(
            tier=ModelTier.LARGE, instructions="i", input="x", output_model=Answer,
            max_output_tokens=10,
        )

    assert scripted.bodies == []


async def test_the_job_and_endpoint_clients_both_retry_twice_in_the_sdk(
    llm_fake: FakeOpenAI,
) -> None:
    for getter in (get_job_llm_client, get_endpoint_llm_client):
        await getter().generate(
            tier=ModelTier.SMALL, instructions="i", input="x", output_model=Answer,
            max_output_tokens=10,
        )

    assert llm_fake.clients == [
        {"max_retries": 2, "timeout": 30.0}, {"max_retries": 2, "timeout": 30.0},
    ]
    assert [call["model"] for call in llm_fake.calls] == ["test-model-small"] * 2
    assert get_job_llm_client() is get_job_llm_client()


def test_a_missing_api_key_raises_a_config_error(
    llm_fake: FakeOpenAI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    monkeypatch.delenv("OPENAI_API_KEY")
    get_settings.cache_clear()

    with pytest.raises(LLMConfigError, match="OPENAI_API_KEY"):
        get_job_llm_client()


async def test_checkpoints_are_written_once_read_back_and_cleared_per_job(
    fake_db: FakeFirestore,
) -> None:
    first = Answer(email="a@x.example", source_url=None)
    await write_checkpoint("job-1", 3, first)
    await write_checkpoint("job-1", 3, Answer(email="b@x.example", source_url=None))
    await write_checkpoint("job-2", 3, first)

    assert await read_checkpoint("job-1", 3, Answer) == first
    assert await read_checkpoint("job-1", 4, Answer) is None
    stored = fake_db.documents["llm_checkpoints/job-1:3"]
    assert stored["job_id"] == "job-1" and stored["created_at"] and stored["updated_at"]

    assert await clear_checkpoints("job-1") == 1
    assert sorted(fake_db.documents) == ["llm_checkpoints/job-2:3"]


async def test_a_checkpoint_not_matching_the_model_is_deleted_and_read_as_absent(
    fake_db: FakeFirestore,
) -> None:
    fake_db.documents["llm_checkpoints/job-1:1"] = {
        "job_id": "job-1", "step": "1", "output": {"unexpected": 1},
        "created_at": "2026-12-11T08:00:00Z", "updated_at": "2026-12-11T08:00:00Z",
    }

    assert await read_checkpoint("job-1", 1, Answer) is None
    assert fake_db.documents == {}
