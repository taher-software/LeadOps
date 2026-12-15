from enum import StrEnum


class Collection(StrEnum):
    """Firestore collection names."""

    RAW_LEADS = "raw_leads"
    JOB_RUNS = "job_runs"
    LEASES = "leases"
    LLM_CHECKPOINTS = "llm_checkpoints"
