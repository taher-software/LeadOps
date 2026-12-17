"""Technical tests of app.email.resend_sender: classification of the Resend errors and the send."""

from collections.abc import Callable

import pytest
from resend.exceptions import ResendError, raise_for_code_and_type

from app.email import (
    EmailConfigError,
    EmailRefusedError,
    get_email_sender,
    idempotency_key,
)
from app.email.resend_sender import classify
from tests.fakes import FakeResend


def resend_error(code: int | str, error_type: str) -> ResendError:
    try:
        raise_for_code_and_type(code=code, error_type=error_type, message="m")
    except ResendError as e:
        return e
    raise AssertionError("unreachable")


@pytest.mark.parametrize(
    ("code", "error_type", "expected"),
    [
        (401, "missing_api_key", EmailConfigError),
        (403, "invalid_api_key", EmailConfigError),
        (403, "validation_error", EmailConfigError),
        ("422", "invalid_from_address", EmailConfigError),
        (400, "invalid_from_address", EmailConfigError),
        (422, "missing_required_field", EmailConfigError),
        (422, "missing_required_fields", EmailConfigError),
        (400, "invalid_parameter", EmailConfigError),
        (422, "invalid_access", EmailConfigError),
        (400, "invalid_region", EmailConfigError),
        (400, "invalid_idempotency_key", EmailConfigError),
        (422, "validation_error", EmailRefusedError),
        (400, "validation_error", EmailRefusedError),
        (404, "not_found", EmailRefusedError),
        (413, "payload_too_large", EmailRefusedError),
        (429, "rate_limit_exceeded", None),
        (429, "daily_quota_exceeded", None),
        (409, "invalid_idempotent_request", None),
        (409, "concurrent_idempotent_requests", None),
        (500, "application_error", None),
        (500, "HttpClientError", None),
        (503, "service_unavailable", None),
        (404, "invalid_from_address", EmailRefusedError),
    ],
)
def test_classify(code: int | str, error_type: str, expected: type[Exception] | None) -> None:
    result = classify(resend_error(code, error_type))
    if expected is None:
        assert result is None
    else:
        assert type(result) is expected
        assert error_type in str(result)


async def test_send_gives_its_key_and_returns_the_message_id(resend_api: FakeResend) -> None:
    key = idempotency_key("ali@example.tn")
    message_id = await get_email_sender().send(
        to="ali@example.tn", subject="S", html="<p>H</p>", idempotency_key=key
    )
    assert message_id == "email-1"
    assert resend_api.calls == [
        {
            "to": "ali@example.tn",
            "from": "Azibodin <hello@azibodin.example>",
            "subject": "S",
            "html": "<p>H</p>",
            "idempotency_key": key,
        }
    ]


@pytest.mark.parametrize("setting", ["RESEND_API_KEY", "RESEND_FROM"])
async def test_missing_setting_is_a_config_error_without_request(
    resend_api: FakeResend, unset_setting: Callable[[str], None], setting: str
) -> None:
    unset_setting(setting)
    with pytest.raises(EmailConfigError, match=setting):
        await get_email_sender().send(to="a@b.tn", subject="S", html="H", idempotency_key="k")
    assert resend_api.calls == []


async def test_refused_address(resend_api: FakeResend) -> None:
    resend_api.refused.add("a@b.tn")
    with pytest.raises(EmailRefusedError) as raised:
        await get_email_sender().send(to="a@b.tn", subject="S", html="H", idempotency_key="k")
    assert "a@b.tn" not in str(raised.value)


async def test_outage_propagates_as_transient(resend_api: FakeResend) -> None:
    resend_api.down_after = 0
    with pytest.raises(ResendError) as raised:
        await get_email_sender().send(to="a@b.tn", subject="S", html="H", idempotency_key="k")
    assert not isinstance(raised.value, (EmailConfigError, EmailRefusedError))


async def test_wrong_key_is_a_config_error(resend_api: FakeResend) -> None:
    resend_api.error = (403, "invalid_api_key")
    with pytest.raises(EmailConfigError):
        await get_email_sender().send(to="a@b.tn", subject="S", html="H", idempotency_key="k")
