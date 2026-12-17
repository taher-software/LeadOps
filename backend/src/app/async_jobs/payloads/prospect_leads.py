from pydantic import BaseModel, Field


class ProspectLeadsPayload(BaseModel):
    """Payload of the `prospect_leads` job."""

    file_id: str = Field(
        min_length=1,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="Google Drive id of the CSV file holding the leads to prospect.",
        examples=["1AbCdEfGhIjKlMnOpQrStUvWxYz_0123456789-ab"],
    )
