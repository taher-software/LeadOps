import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

from ...globals.enum import JobType


class JobMessage(BaseModel):
    """
    Envelope for every async job published to Pub/Sub.

    Publish with the job type as a message attribute too, so subscriptions
    can filter or route on it without decoding the body:

        job = JobMessage(job_type=JobType.X, payload={...})
        get_pubsub_client().publish(job, **job.attributes)

    Decode on the receiving side with `JobMessage.model_validate_json(data)`.
    """

    # Stable ID for the job. Pass a deterministic one (e.g. derived from the
    # job's inputs) to make publishing the same job twice detectable, since
    # handlers must be idempotent under Pub/Sub's at-least-once delivery.
    job_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    job_type: JobType
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    payload: dict[str, Any] = Field(default_factory=dict)

    @property
    def attributes(self) -> dict[str, str]:
        """Pub/Sub message attributes for this job."""
        return {"job_type": self.job_type.value, "job_id": self.job_id}
