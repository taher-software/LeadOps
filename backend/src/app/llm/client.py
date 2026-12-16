"""
OpenAI client wrapper: the only module of the app that imports the `openai` SDK.

    from app.llm import ModelTier, get_job_llm_client

    result = await get_job_llm_client().generate(
        tier=ModelTier.MEDIUM, instructions=INSTRUCTIONS, input=data.model_dump_json(),
        output_model=Answer, max_output_tokens=400, web_search=True,
    )
    answer = result.output                          # an `Answer`, already validated

`generate` makes one call to OpenAI's Responses API with a structured output (the SDK builds the
JSON schema from `output_model` and parses the answer into it), `max_output_tokens` always set,
and `store=False` (OpenAI keeps no copy of the call). `web_search=True` enables OpenAI's hosted
`web_search` tool: the model searches the web itself within the same call.

Invalid output (a refusal, an incomplete or unparsable answer, a value refused by
`output_model`): one corrective call that sends back what was wrong, then `LLMOutputError`.

Errors (never an `openai` exception):
    - 429, 408, 409, 5xx, timeout, connection error -> `LLMTransientError`
    - 429 with code `insufficient_quota`             -> `LLMRequestError` (no credit left: the
      same request fails until the account is topped up)
    - 400, 401, 403, 404, 422 and any other 4xx    -> `LLMRequestError`
    - a tier with no model ID set                   -> `LLMConfigError`

Retries of transient errors are made by one layer only: the SDK (`max_retries`, honoring
`retry-after`), for job and endpoint clients alike. Never wrap a call in a retry loop. The SDK
retries any 429 before this mapping sees it, `insufficient_quota` included (refused requests).

Each call is logged with its tier, model, token counts, latency and outcome; never the
instructions, the input or the output.
"""

# Annotations stay unevaluated: tests replace `AsyncOpenAI` (a class) by a factory function,
# possibly before this module is first imported.
from __future__ import annotations

import logging
import time
from typing import Any

import openai
import pydantic
from openai import AsyncOpenAI
from pydantic import BaseModel, SecretStr

from .errors import LLMConfigError, LLMOutputError, LLMRequestError, LLMTransientError
from .models import LLMResult, ModelTier

logger = logging.getLogger(__name__)

# HTTP statuses after which the same request may succeed later.
TRANSIENT_STATUSES = frozenset({408, 409, 429})

# OpenAI error codes that make a transient status a request error: the same request keeps
# failing until someone acts (a 429 for an exhausted credit, not a rate limit).
REQUEST_ERROR_CODES = frozenset({"insufficient_quota"})

# Message of the corrective call, after the original input. `{problem}` names what was wrong.
CORRECTION = (
    "Your previous answer was not a valid answer to the request above: {problem}. "
    "Answer again, following the requested output schema exactly."
)


def _transport_error(error: openai.OpenAIError) -> LLMTransientError | LLMRequestError:
    """Map an SDK error to the error callers see. The message holds the HTTP status, the error
    type and OpenAI's error code only, never OpenAI's error text (it may quote the input)."""
    if isinstance(error, openai.APITimeoutError):
        return LLMTransientError("OpenAI did not answer in time")
    if isinstance(error, openai.APIConnectionError):
        return LLMTransientError("Could not connect to OpenAI")
    if isinstance(error, openai.APIStatusError):
        status = error.status_code
        code = f", code {error.code}" if isinstance(error.code, str) else ""
        message = f"OpenAI answered {status} ({type(error).__name__}{code})"
        if error.code in REQUEST_ERROR_CODES:
            return LLMRequestError(message)
        if status in TRANSIENT_STATUSES or status >= 500:
            return LLMTransientError(message)
        return LLMRequestError(message)
    return LLMRequestError(f"OpenAI client error ({type(error).__name__})")


def _describe_invalid(error: pydantic.ValidationError) -> tuple[str, str]:
    """What the corrective call is told (field and reason) and the error kinds for the
    exception, both without the invalid values."""
    details = error.errors(include_url=False, include_input=False, include_context=False)
    told = "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or 'answer'}: {item['msg']}"
        for item in details
    )
    kinds = ", ".join(sorted({item["type"] for item in details}))
    return told, kinds


class _Usage:
    """Tokens of the calls of one `generate`, summed."""

    def __init__(self) -> None:
        self.input_tokens = self.output_tokens = self.cached_tokens = 0

    def add(self, response: Any) -> tuple[int, int, int]:
        usage = getattr(response, "usage", None)
        if usage is None:
            return 0, 0, 0
        details = getattr(usage, "input_tokens_details", None)
        counts = (
            usage.input_tokens or 0,
            usage.output_tokens or 0,
            (getattr(details, "cached_tokens", 0) or 0) if details is not None else 0,
        )
        self.input_tokens += counts[0]
        self.output_tokens += counts[1]
        self.cached_tokens += counts[2]
        return counts


class LLMClient:
    """
    Thin wrapper around `openai.AsyncOpenAI` for structured calls to the Responses API.

    The SDK client is created lazily (on the first call) and can be injected, so importing or
    instantiating this class never opens a connection and tests can pass a fake client.
    Use the getters of `app.llm` (`get_job_llm_client`, `get_endpoint_llm_client`) rather
    than building one.
    """

    def __init__(
        self,
        api_key: SecretStr,
        models: dict[ModelTier, str],
        max_retries: int,
        timeout: float,
        client: AsyncOpenAI | None = None,
    ) -> None:
        """
        Args:
            api_key: OpenAI API key.
            models: Model ID of each configured tier; a tier left out raises `LLMConfigError`
                when it is used.
            max_retries: Retries the SDK makes on a transient error (2 from the getters of
                `app.llm`, the only retry layer of LLM calls).
            timeout: Seconds to wait for each request.
            client: An already-constructed SDK client (or a test double). If omitted, one is
                created on first use.

        Raises:
            ValueError: If an argument is invalid.
        """
        if not isinstance(api_key, SecretStr) or not api_key.get_secret_value():
            raise ValueError("api_key must be a non-empty SecretStr")
        for tier, model in models.items():
            if not isinstance(tier, ModelTier) or not isinstance(model, str) or not model:
                raise ValueError("models must map a ModelTier to a non-empty model ID")
        if not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError("max_retries must be an int >= 0")
        if timeout <= 0:
            raise ValueError("timeout must be positive")

        self._api_key = api_key
        self._models = dict(models)
        self._max_retries = max_retries
        self._timeout = timeout
        self._client = client

    @property
    def max_retries(self) -> int:
        """Retries the SDK makes on a transient error."""
        return self._max_retries

    @property
    def client(self) -> AsyncOpenAI:
        """The underlying SDK client, created on first use."""
        if self._client is None:
            logger.info("Initializing OpenAI client", extra={"max_retries": self._max_retries})
            self._client = AsyncOpenAI(
                api_key=self._api_key.get_secret_value(),
                max_retries=self._max_retries,
                timeout=self._timeout,
            )
        return self._client

    def model_of(self, tier: ModelTier) -> str:
        """Model ID of `tier`.

        Raises:
            LLMConfigError: If no model ID is set for this tier.
        """
        model = self._models.get(tier)
        if not model:
            raise LLMConfigError(
                f"No model set for the {tier.name} tier: set LLM_MODEL_{tier.name}"
            )
        return model

    async def generate[T: BaseModel](
        self,
        *,
        tier: ModelTier,
        instructions: str,
        input: str,
        output_model: type[T],
        max_output_tokens: int,
        web_search: bool = False,
    ) -> LLMResult[T]:
        """
        Make one structured call, plus one corrective call if the output is invalid.

        Args:
            tier: Model tier of the call.
            instructions: The fixed instructions (system prompt). Keep them constant across
                calls, with no per-call data, so OpenAI caches them.
            input: The per-call data, as text.
            output_model: Pydantic model the answer is parsed into (its JSON schema is sent).
            max_output_tokens: Upper bound of the output tokens (reasoning included).
            web_search: True to let the model search the web (OpenAI's `web_search` tool).

        Returns:
            The validated output and its usage.

        Raises:
            ValueError: If an argument is invalid.
            LLMConfigError: If no model ID is set for `tier`.
            LLMTransientError: Rate limit, 5xx, timeout or connection error, after the SDK
                retries.
            LLMRequestError: The request was refused (400, 401, 403, 404, 422, 429
                `insufficient_quota`...).
            LLMOutputError: No valid output, even after one corrective call.
        """
        if not isinstance(instructions, str) or not instructions.strip():
            raise ValueError("instructions must be a non-empty string")
        if not isinstance(input, str) or not input.strip():
            raise ValueError("input must be a non-empty string")
        if not isinstance(max_output_tokens, int) or max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be a positive int")
        if not (isinstance(output_model, type) and issubclass(output_model, BaseModel)):
            raise ValueError("output_model must be a pydantic model class")

        model = self.model_of(tier)
        usage = _Usage()
        request: dict[str, Any] = {
            "model": model,
            "instructions": instructions,
            "text_format": output_model,
            "max_output_tokens": max_output_tokens,
            "store": False,
        }
        if web_search:
            request["tools"] = [{"type": "web_search"}]

        context = {"tier": tier.value, "model": model, "web_search": web_search}
        output, problem, kinds = await self._call(request, input, output_model, usage, context, 1)
        if output is None:
            correction = [
                {"role": "user", "content": input},
                {"role": "user", "content": CORRECTION.format(problem=problem)},
            ]
            output, problem, kinds = await self._call(
                request, correction, output_model, usage, context, 2
            )
        if output is None:
            raise LLMOutputError(f"No valid structured output after one correction ({kinds})")

        return LLMResult[output_model](  # type: ignore[valid-type]
            output=output,
            model=model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
        )

    async def _call[T: BaseModel](
        self,
        request: dict[str, Any],
        input: str | list[dict[str, str]],
        output_model: type[T],
        usage: _Usage,
        context: dict[str, Any],
        attempt: int,
    ) -> tuple[T | None, str, str]:
        """One request. Returns the valid output, or None with what was wrong (for the
        corrective call) and the error kinds (for the exception and the logs)."""
        start = time.monotonic()
        log = {**context, "attempt": attempt}
        try:
            response = await self.client.responses.parse(input=input, **request)  # type: ignore[arg-type]
        except pydantic.ValidationError as error:
            told, kinds = _describe_invalid(error)
            self._log("invalid_output", log, start, None, kinds=kinds)
            return None, told, kinds
        except openai.OpenAIError as error:
            mapped = _transport_error(error)
            self._log("error", log, start, None, error=str(mapped))
            raise mapped from None

        counts = usage.add(response)
        output = response.output_parsed
        if isinstance(output, output_model):
            self._log("ok", log, start, counts)
            return output, "", ""

        refused = any(
            getattr(content, "type", None) == "refusal"
            for item in response.output or []
            if getattr(item, "type", None) == "message"
            for content in getattr(item, "content", None) or []
        )
        if refused:
            told, kinds = "you refused to answer", "refusal"
        elif response.status == "incomplete":
            reason = getattr(response.incomplete_details, "reason", None) or "unknown"
            told, kinds = f"the answer was cut short ({reason}); keep it shorter", f"incomplete:{reason}"
        else:
            told, kinds = "no structured answer was given", "no_output"
        self._log("invalid_output", log, start, counts, kinds=kinds)
        return None, told, kinds

    @staticmethod
    def _log(
        outcome: str,
        context: dict[str, Any],
        start: float,
        counts: tuple[int, int, int] | None,
        **details: str,
    ) -> None:
        """Log one request: tier, model, tokens, latency, outcome; never any content."""
        extra: dict[str, Any] = {
            **context,
            "outcome": outcome,
            "latency_ms": round((time.monotonic() - start) * 1000),
            **details,
        }
        if counts is not None:
            extra.update(input_tokens=counts[0], output_tokens=counts[1], cached_tokens=counts[2])
        level = logging.INFO if outcome == "ok" else logging.WARNING
        logger.log(level, "LLM call %s", outcome, extra=extra)
