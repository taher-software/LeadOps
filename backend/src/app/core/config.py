from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    App configuration, read from environment variables (case-insensitive)
    or from a local `.env` file. Required fields have no default: the app
    fails fast on the first `get_settings()` call if they are missing.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # GCP project hosting Pub/Sub (and Firestore).
    google_cloud_project: str

    # Pub/Sub topic that async jobs are published to (topic ID, not the full path).
    pubsub_jobs_topic: str

    # Seconds to wait for Pub/Sub to confirm a publish before failing.
    pubsub_publish_timeout: float = 30.0

    # Minimum level of the JSON logs written to stdout (DEBUG, INFO, WARNING, ERROR, CRITICAL).
    log_level: str = "INFO"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the app settings, loaded once on first call."""
    return Settings()  # type: ignore[call-arg]  # values come from the environment
