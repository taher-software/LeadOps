"""Technical tests of app.email.alert: content of the alert and send_admin_alert never raising."""

import hashlib
from collections.abc import Callable

import pytest

from app.core.config import get_settings
from app.email import AlertReason, alert_idempotency_key, build_alert, get_email_sender, send_admin_alert
from tests.fakes import FakeResend

ADMIN = "admin@azibodin.example"


@pytest.fixture
def admin_email(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("ADMIN_EMAIL", ADMIN)
    get_settings.cache_clear()
    get_email_sender.cache_clear()
    return ADMIN


@pytest.mark.parametrize("reason", list(AlertReason))
def test_every_reason_names_the_file_and_what_to_do(reason: AlertReason) -> None:
    alert = build_alert(file_id="file-<1>", reason=reason, detail='a "b" <c>')

    assert "file-&lt;1&gt;" in alert.html and "file-<1>" not in alert.html
    assert "a &quot;b&quot; &lt;c&gt;" in alert.html
    assert "À faire" in alert.html
    assert alert.subject.startswith("[LeadOps]")


def test_the_name_conflict_alert_asks_to_merge_and_never_delete_both() -> None:
    alert = build_alert(file_id="f", reason=AlertReason.TRACK_FILE_CONFLICT)

    assert "Fusionnez" in alert.html
    assert "Ne supprimez jamais tous les fichiers" in alert.html


def test_idempotency_key_is_the_sha256_of_alert_and_job_id() -> None:
    assert alert_idempotency_key("job-1") == hashlib.sha256(b"alert:job-1").hexdigest()


async def test_send_emails_the_admin_once_per_job(admin_email: str, resend_api: FakeResend) -> None:
    for _ in range(2):
        await send_admin_alert(file_id="f1", reason=AlertReason.TRACK_FILE_UNREADABLE, job_id="j1")

    assert resend_api.sent == [ADMIN]
    assert [call["idempotency_key"] for call in resend_api.calls] == [alert_idempotency_key("j1")] * 2
    assert "f1" in resend_api.calls[0]["html"]


async def test_without_admin_email_nothing_is_sent(resend_api: FakeResend) -> None:
    await send_admin_alert(file_id="f1", reason=AlertReason.SENDER_CONFIG, job_id="j1")

    assert resend_api.calls == []


@pytest.mark.parametrize("error", [(401, "missing_api_key"), (422, "validation_error"), (500, "application_error")])
async def test_a_failing_send_is_logged_and_never_raised(
    admin_email: str, resend_api: FakeResend, error: tuple[int, str], caplog: pytest.LogCaptureFixture
) -> None:
    resend_api.error = error

    await send_admin_alert(file_id="f1", reason=AlertReason.SOURCE_FILE_REFUSED, job_id="j1")

    assert "Admin alert not sent" in caplog.text
    assert ADMIN not in caplog.text


async def test_a_missing_sender_setting_is_logged_and_never_raised(
    admin_email: str, resend_api: FakeResend, unset_setting: Callable[[str], None]
) -> None:
    unset_setting("RESEND_API_KEY")

    await send_admin_alert(file_id="f1", reason=AlertReason.TRACK_FILE_CONFLICT, job_id="j1")

    assert resend_api.calls == []
