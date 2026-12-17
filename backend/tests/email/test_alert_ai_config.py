"""Technical tests: the AI_CONFIG warning alert (text and idempotency key)."""

import hashlib

from app.email import AlertReason, alert_idempotency_key, build_alert


def test_ai_config_alert_names_openai_and_says_the_file_goes_on() -> None:
    alert = build_alert(file_id="file-1", reason=AlertReason.AI_CONFIG, detail="invalid key")
    text = f"{alert.subject}\n{alert.html}".lower()

    assert "openai" in text
    assert "resend" not in text
    assert "file-1" in alert.html
    assert "continue" in alert.html
    assert "failed" not in text


def test_ai_config_key_differs_from_the_stop_alert_of_the_same_job() -> None:
    assert alert_idempotency_key("j1", AlertReason.AI_CONFIG) == hashlib.sha256(
        b"alert:j1:ai_config"
    ).hexdigest()
    assert alert_idempotency_key("j1", AlertReason.SENDER_CONFIG) == alert_idempotency_key("j1")
