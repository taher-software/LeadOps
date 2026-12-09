from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, Field


class RawLeadsStatus(StrEnum):
    """Where the prospection of one leads file stands."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


def _is_unset(value: object) -> bool:
    """Daily cap fields left unset are not stored: a new document has neither of them."""
    return value is None


class RawLeads(BaseModel):
    """Prospection of one leads file, stored in `raw_leads/{file_id}`.

    `batch_date` and `rows_today` (daily cap) are absent from a document until its first batch,
    and left out of a dump while unset.
    """

    file_id: str = Field(min_length=1, description="Google Drive id of the CSV file.")
    index: int = Field(
        default=1, ge=1, description="Position in the file; 1 at the first launch, kept on a relaunch."
    )
    status: RawLeadsStatus = Field(description="Current status of the prospection.")
    batch_date: str | None = Field(
        default=None,
        exclude_if=_is_unset,
        description=(
            "Day of the last batch, `YYYY-MM-DD` in Africa/Tunis; absent until the first batch "
            "of the daily cap."
        ),
        examples=["2026-12-09"],
    )
    rows_today: int | None = Field(
        default=None,
        ge=0,
        exclude_if=_is_unset,
        description=(
            "Rows processed on `batch_date` (0 to 50, the daily cap), sent or not; absent until "
            "the first batch of the daily cap."
        ),
        examples=[50],
    )
    created_at: AwareDatetime = Field(description="First launch of the file (UTC).")
    updated_at: AwareDatetime = Field(description="Last change of the document (UTC).")
