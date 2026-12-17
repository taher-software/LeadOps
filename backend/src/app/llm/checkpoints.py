"""
Checkpoints of a job's LLM steps, in Firestore: a retried job pays no step twice.

    from app.llm import clear_checkpoints, read_checkpoint, write_checkpoint

    found = await read_checkpoint(job_id, row, FindEmailOutput)    # None: step not done yet
    if found is None:
        found = ...                                                 # the LLM step
        await write_checkpoint(job_id, row, found)
    ...
    await clear_checkpoints(job_id)       # by the handler, after the completion marker only

Each step's validated output is stored in `llm_checkpoints/{job_id}:{step}`, with `job_id` as a
field so that `clear_checkpoints` deletes every checkpoint of the job in one query. Checkpoints
survive a failed attempt and an exhausted job; nothing deletes them but `clear_checkpoints`.

A checkpoint is written once: if one already exists (two deliveries of the same job running at
once), the first one is kept. A stored checkpoint that no longer matches the output model (the
model changed between two deliveries) is deleted and read as absent, so the step runs again.

Logs name the document ids only, never the stored output.
"""

import logging
from typing import Any

from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from ..core.clock import now
from ..gcp import AlreadyExists, get_async_firestore_client
from ..globals.enum.collection import Collection

logger = logging.getLogger(__name__)


class Checkpoint(BaseModel):
    """Validated output of one LLM step of a job, stored in `llm_checkpoints/{job_id}:{step}`."""

    job_id: str = Field(min_length=1, description="Job the step belongs to.")
    step: str = Field(min_length=1, description="Step name, unique within the job.")
    output: dict[str, Any] = Field(description="The step's validated output, as JSON.")
    created_at: AwareDatetime = Field(description="Creation of the checkpoint (UTC).")
    updated_at: AwareDatetime = Field(description="Last change of the document (UTC).")


def checkpoint_id(job_id: str, step: str | int) -> str:
    """Document id of a step's checkpoint, `{job_id}:{step}`.

    Raises:
        ValueError: If `job_id` or `step` is blank or contains '/'.
    """
    parts = (job_id, str(step))
    if not all(isinstance(part, str) and part.strip() and "/" not in part for part in parts):
        raise ValueError("job_id and step must be non-blank and contain no '/'")
    return f"{job_id}:{step}"


async def read_checkpoint[T: BaseModel](
    job_id: str, step: str | int, output_model: type[T]
) -> T | None:
    """Return the stored output of this step, or None if the step has no valid checkpoint."""
    document_id = checkpoint_id(job_id, step)
    db = get_async_firestore_client()
    stored = await db.get_document(Collection.LLM_CHECKPOINTS, document_id)
    if stored is None:
        return None
    try:
        return output_model.model_validate(Checkpoint.model_validate(stored).output)
    except ValidationError:
        logger.warning(
            "Invalid LLM checkpoint deleted, the step runs again",
            extra={"checkpoint_id": document_id},
        )
        await db.delete_document(Collection.LLM_CHECKPOINTS, document_id)
        return None


async def write_checkpoint(job_id: str, step: str | int, output: BaseModel) -> None:
    """Store the validated output of this step; an existing checkpoint is kept as it is."""
    document_id = checkpoint_id(job_id, step)
    moment = now()
    checkpoint = Checkpoint(
        job_id=job_id,
        step=str(step),
        output=output.model_dump(mode="json"),
        created_at=moment,
        updated_at=moment,
    )
    try:
        await get_async_firestore_client().create_document(
            Collection.LLM_CHECKPOINTS, checkpoint.model_dump(mode="json"), document_id=document_id
        )
    except AlreadyExists:
        logger.info("LLM checkpoint already stored, kept", extra={"checkpoint_id": document_id})


async def clear_checkpoints(job_id: str) -> int:
    """Delete every checkpoint of this job; returns how many were deleted.

    Raises:
        ValueError: If `job_id` is blank.
    """
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("job_id must be a non-blank string")
    return await get_async_firestore_client().delete_matching_documents(
        Collection.LLM_CHECKPOINTS, {"job_id": job_id}
    )
