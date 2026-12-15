"""Errors of an LLM call, as callers see them: never an `openai` exception.

- `LLMTransientError`: rate limit (429), provider error (5xx, 408, 409), timeout or connection
  error. The same call may succeed later: a job lets it propagate so its handler retries.
- `LLMRequestError`: the request itself is refused (400, 401, 403, 404, 422, any other 4xx).
  The same request fails the same way, so it is a `FunctionalJobError`: never retried.
- `LLMConfigError`: a setting is missing (API key, model ID of a tier). A `LLMRequestError`.
- `LLMOutputError`: the model gave no valid structured output (refusal, unparsable, incomplete,
  fails the output model), even after one corrective call. A `FunctionalJobError`.

Messages name the HTTP status, the error type or the setting, never a prompt, an input or an
output.
"""

from ..globals.error import FunctionalJobError


class LLMTransientError(Exception):
    """The LLM call failed for a reason that may pass: retry it later."""


class LLMRequestError(FunctionalJobError):
    """The LLM provider refused the request; the same request would fail the same way."""


class LLMConfigError(LLMRequestError):
    """An LLM setting is missing; no call can be made until it is set."""


class LLMOutputError(FunctionalJobError):
    """The model gave no valid structured output, even after one corrective call."""
