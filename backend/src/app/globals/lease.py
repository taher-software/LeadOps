from pydantic import AwareDatetime, BaseModel, Field


class Lease(BaseModel):
    """Exclusive right of one job to run, stored in `leases/{name}` (e.g. `leases/prospection`).

    Taken and released through `FirestoreClient.acquire_lease` / `release_lease` (one Firestore
    transaction each). Another job may take it over once `expires_at` is past.
    """

    holder: str = Field(min_length=1, description="`job_id` of the job holding the lease.")
    expires_at: AwareDatetime = Field(
        description="End of the lease (UTC); past it, another job may take it over."
    )
    created_at: AwareDatetime = Field(description="When the holder took the lease (UTC).")
    updated_at: AwareDatetime = Field(description="Last change of the document (UTC).")

    model_config = {
        "json_schema_extra": {
            "example": {
                "holder": "3f0c9a52-6d1e-4b7a-9a3e-0f6f2b1c8d47",
                "expires_at": "2026-12-09T09:15:00Z",
                "created_at": "2026-12-09T09:00:00Z",
                "updated_at": "2026-12-09T09:00:00Z",
            }
        }
    }
