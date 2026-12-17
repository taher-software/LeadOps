"""Model tiers and the result of an LLM call."""

from enum import StrEnum

from pydantic import BaseModel, Field


class ModelTier(StrEnum):
    """Size of model a call needs; each tier maps to a model ID set in the settings.

    - `SMALL`: classification, field extraction, routing, yes/no checks (`LLM_MODEL_SMALL`).
    - `MEDIUM`: drafting, summaries, web research, analysis of several sources
      (`LLM_MODEL_MEDIUM`).
    - `LARGE`: multi-constraint reasoning where MEDIUM measurably fails (`LLM_MODEL_LARGE`).
    """

    SMALL = "small"
    MEDIUM = "medium"
    LARGE = "large"


class LLMResult[T: BaseModel](BaseModel):
    """The validated output of one `LLMClient.generate`, with its usage (summed over the
    corrective call, when one was made)."""

    output: T = Field(description="The structured output, validated against the output model.")
    model: str = Field(description="Model ID that answered.")
    input_tokens: int = Field(description="Input tokens billed, cached ones included.")
    output_tokens: int = Field(description="Output tokens billed, reasoning ones included.")
    cached_tokens: int = Field(description="Input tokens served from OpenAI's prompt cache.")
