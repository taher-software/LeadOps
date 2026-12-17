"""Input models of the worker routes."""

from pydantic import BaseModel, Field


class PubSubMessage(BaseModel):
    """Message of a Pub/Sub push; its other fields are not used."""

    data: str = Field(description="`JobMessage` as JSON, encoded in base64.")


class PubSubEnvelope(BaseModel):
    """Body of a Pub/Sub push; its other fields are not used."""

    message: PubSubMessage = Field(description="The pushed message.")
