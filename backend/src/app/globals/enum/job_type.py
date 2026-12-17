from enum import StrEnum


class JobType(StrEnum):
    """
    Every async job the system can run. Each member maps to one handler in
    `app/async_jobs/`.

    To add a job: add a member here (value in snake_case), write its handler,
    and register it. Never rename or remove a value that may still be in
    flight on Pub/Sub, since queued messages carry it.
    """

    PROSPECT_LEADS = "prospect_leads"
