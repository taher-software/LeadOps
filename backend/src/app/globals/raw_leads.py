from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, Field


class RawLeadsStatus(StrEnum):
    """Where the prospection of one leads file stands."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class RawLeads(BaseModel):
    """Prospection of one leads file, stored in `raw_leads/{file_id}`."""

    file_id: str = Field(min_length=1, description="Google Drive id of the CSV file.")
    index: int = Field(
        default=1, ge=1, description="Position in the file; 1 at the first launch, kept on a relaunch."
    )
    status: RawLeadsStatus = Field(description="Current status of the prospection.")
    created_at: AwareDatetime = Field(description="First launch of the file (UTC).")
    updated_at: AwareDatetime = Field(description="Last change of the document (UTC).")
