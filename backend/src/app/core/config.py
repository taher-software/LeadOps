from functools import lru_cache

from pydantic import Field, SecretStr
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

    # Cloud Tasks (optional: only the jobs sent through Cloud Tasks need them; the
    # getters in app.gcp raise a clear error naming what is missing).
    # Queue region, e.g. europe-west1.
    cloud_tasks_location: str | None = None
    # Queue ID (not the full path); create the queue in the console first.
    cloud_tasks_queue: str | None = None
    # Base URL of this API as deployed (e.g. the Cloud Run service URL); tasks are
    # POSTed to its /cloud_task route, and it is also the OIDC audience.
    cloud_tasks_service_url: str | None = None
    # Service account whose OIDC token signs each task request. Optional: when unset,
    # the service account the app runs as is used (a local user login must impersonate one).
    cloud_tasks_service_account: str | None = None
    # Seconds to wait for Cloud Tasks to accept a task before failing.
    cloud_tasks_timeout: float = 30.0

    # Google Drive (optional: the getters in app.gcp raise a clear error naming what is
    # missing). Drive is accessed as one Google user through an OAuth refresh token; get
    # it once with scripts/drive_oauth_consent.py.
    # ID and secret of the OAuth client (type "Desktop app") in the GCP console.
    drive_client_id: str | None = None
    drive_client_secret: SecretStr | None = None
    # Refresh token of the Google user whose Drive is used.
    drive_refresh_token: SecretStr | None = None
    # Folder that uploads go to by default (the ID in the folder's URL); unset = My Drive root.
    drive_folder_id: str | None = None
    # Seconds to wait for each HTTP request to Drive.
    drive_timeout: float = 60.0

    # Email (optional at startup: app.email raises a clear error naming what is missing
    # when an email is built or sent).
    # Resend API key (https://resend.com/api-keys), with the "sending access" permission.
    resend_api_key: SecretStr | None = None
    # Sender of the emails, on a domain verified in Resend, e.g. "Azibodin <hello@azibodin.com>".
    resend_from: str | None = None
    # Base URL of the deployed newsletter answer page; the invitation links point to
    # {newsletter_base_url}/newsletter-response.
    newsletter_base_url: str | None = None
    # SECRET_KEY of the deployed newsletter answer page: it signs the tokens of the links,
    # so the page can read them.
    newsletter_secret_key: SecretStr | None = None
    # Seconds to wait between two emails sent in a batch. Resend allows about 2 requests per
    # second by default, and a rate-limit answer makes the whole batch start again.
    email_send_interval_seconds: float = Field(default=0.6, ge=0)
    # Address that receives an alert when a leads file is stopped as failed (optional: unset,
    # the failure is only logged). Sent through the same Resend sender as the invitations.
    admin_email: str | None = None

    # Seconds a prospection job holds the lease `leases/prospection` (one job at a time, all
    # files). Past it, another job takes the lease over: keep it longer than the longest
    # delivery (3 attempts, Drive and email retries included).
    prospection_lease_seconds: float = Field(default=900, gt=0)

    # OpenAI (optional at startup: app.llm raises a clear error naming what is missing when an
    # LLM client is built). API key from https://platform.openai.com/api-keys.
    openai_api_key: SecretStr | None = None
    # Model ID of each tier (SMALL: extraction and classification, MEDIUM: drafting and web
    # research, LARGE: multi-constraint reasoning). Check them on OpenAI's models and pricing pages.
    llm_model_small: str | None = None
    llm_model_medium: str | None = None
    llm_model_large: str | None = None
    # Seconds to wait for each request to OpenAI. A web search takes up to about a minute; keep
    # 5 rounds of searches (50 rows, 10 at a time) well inside the 10 min Pub/Sub push deadline.
    llm_timeout: float = Field(default=90.0, gt=0)

    # Minimum level of the JSON logs written to stdout (DEBUG, INFO, WARNING, ERROR, CRITICAL).
    log_level: str = "INFO"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the app settings, loaded once on first call."""
    return Settings()  # type: ignore[call-arg]  # values come from the environment
