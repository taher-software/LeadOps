# LeadOps

Backend of the Azibodin prospecting system: FastAPI on Google Cloud (Pub/Sub, Cloud Tasks,
Firestore), Google Drive for the leads files, Resend for the emails. All code is in `backend/`.

## Local setup

```bash
cd backend
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env          # then set real values; every setting is documented there
.venv/bin/uvicorn app.main:app --app-dir src --reload
```

Google Drive is accessed as one Google user. Get its refresh token once with
`.venv/bin/python scripts/drive_oauth_consent.py` (see `.env.example`).

## Tests

```bash
cd backend
.venv/bin/pytest -q
```

Tests never reach GCP, Drive, Resend, OpenAI or the web: they are faked below their SDKs (`tests/fakes.py`,
`tests/conftest.py`). The clock is fixed to a working day (Wednesday 10:00 Africa/Tunis), so the
suite gives the same result on any day. Lint and typecheck are not configured.

## Leads prospection

`POST /leads/prospection {"file_id": "<Drive id of a CSV>"}` launches a leads file. The job
`prospect_leads` then emails the Azibodin invitation to 50 rows per working day (Monday to Friday,
Africa/Tunis), until the end of the file:

- the first batch is sent at launch (a launch on a weekend waits for Monday 09:00);
- each batch that leaves rows schedules the next one through Cloud Tasks, at 09:00 Africa/Tunis on
  the next working day;
- `track_prospection.csv` on Drive records every row processed, and no address is ever emailed
  twice;
- one prospection job runs at a time, for all files (a Firestore lease in `leases/prospection`);
- a failure that needs a person (file refused, sender misconfigured, track file unreadable,
  duplicated or read-only) marks the file `failed` and emails `ADMIN_EMAIL`; fix it and launch
  the file again: it resumes where it stopped;
- a file still `running` with no progress for 4 days can be launched again too;
- a row with an empty email (and a company name) gets an AI web search (OpenAI) before the batch
  is sent: an address is kept only if it is written on the page it was found on, and it is
  written in the row's `email` column of the track file. A failed search never stops the job:
  the row stays without address. If OpenAI refuses the searches (key, quota, model setting), the
  remaining searches are skipped and one alert naming OpenAI is emailed to `ADMIN_EMAIL`.

The state of a file is in Firestore, `raw_leads/{file_id}`: `status`, `index` (next row),
`batch_date` and `rows_today` (daily cap).

### Before the first real run

Infrastructure (created outside the code):

- [ ] **Pub/Sub**: the topic `PUBSUB_JOBS_TOPIC` and a push subscription to `<service>/pubsub_job`,
      authenticated with OIDC, with a **retry policy** (exponential backoff, e.g. min 10 s,
      max 600 s). Without it, a 503 is redelivered at once. Messages are kept 7 days.
- [ ] **Cloud Tasks**: the queue `CLOUD_TASKS_QUEUE` in `CLOUD_TASKS_LOCATION`, with **unlimited
      attempts** (`--max-attempts=-1`, no `--max-retry-duration`) and a backoff (e.g. min 10 s,
      max 300 s). At 09:00 every file's task fires at once and all but one answer 503 (lease
      busy) until their turn: a bounded queue would drop them and stop those files silently.
- [ ] **Grants**: the service account of the app can enqueue tasks
      (`roles/cloudtasks.enqueuer`) and act as `CLOUD_TASKS_SERVICE_ACCOUNT`
      (`roles/iam.serviceAccountUser`); that account can invoke the service
      (`roles/run.invoker`). A missing grant or queue is retried like an outage, with no alert.
- [ ] **Firestore**: the database of `GOOGLE_CLOUD_PROJECT` (collections `raw_leads`,
      `job_runs`, `leases`, `llm_checkpoints` are created on first write).
- [ ] **Image**: dependencies from `requirements.txt` (`tzdata` included: the time zone
      Africa/Tunis must be available).

Settings (`backend/.env.example`):

- [ ] `CLOUD_TASKS_LOCATION`, `CLOUD_TASKS_QUEUE`, `CLOUD_TASKS_SERVICE_URL` (the deployed URL;
      tasks POST to `/cloud_task`), `CLOUD_TASKS_SERVICE_ACCOUNT`.
- [ ] `DRIVE_CLIENT_ID`, `DRIVE_CLIENT_SECRET`, `DRIVE_REFRESH_TOKEN`, and `DRIVE_FOLDER_ID` (the
      folder of `track_prospection.csv`). The consent screen must be published, or the token
      expires after 7 days.
- [ ] `RESEND_API_KEY`, `RESEND_FROM` (a verified domain), `NEWSLETTER_BASE_URL`,
      `NEWSLETTER_SECRET_KEY`.
- [ ] `ADMIN_EMAIL` (alerts; unset, failures are only logged).
- [ ] `OPENAI_API_KEY` and `LLM_MODEL_MEDIUM` (email search; the account needs credit and access
      to the web search tool). Missing, rows without email are sent nothing and one alert is
      emailed. Optional: `LLM_TIMEOUT`.
- [ ] Optional: `EMAIL_SEND_INTERVAL_SECONDS` (0.6), `PROSPECTION_LEASE_SECONDS` (900).

First run:

- [ ] Launch a small test CSV whose addresses are your own, on a working day.
- [ ] Check: the emails arrive, `track_prospection.csv` appears in `DRIVE_FOLDER_ID` with
      `sent` = `yes`, `raw_leads/{file_id}` has moved, and a task for the next working day
      09:00 is in the queue.
- [ ] Include one row with an empty email and a real company name: the track row shows the
      address found, or stays empty.
- [ ] Launch it again: 409 (running). Nothing is emailed twice.
- [ ] Only then launch a real leads file.
