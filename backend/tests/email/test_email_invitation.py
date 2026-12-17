"""Technical tests of app.email.invitation: deterministic body, readable token, settings."""

import html
import re
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import pytest
from itsdangerous import URLSafeTimedSerializer

from app.email import CAMPAIGN, SUBJECT, EmailConfigError, build_invitation, idempotency_key


def links(body: str) -> list[str]:
    return [html.unescape(href) for href in re.findall(r'href="([^"]+)"', body)]


def test_same_address_gives_the_same_email() -> None:
    assert build_invitation(" Ali@Example.TN ") == build_invitation("ali@example.tn")


def test_token_is_readable_by_the_answer_page(email_settings: dict[str, str]) -> None:
    invitation = build_invitation("ali@example.tn")
    assert invitation.subject == SUBJECT
    hrefs = links(invitation.html)
    assert [parse_qs(urlsplit(h).query)["answer"] for h in hrefs] == [["yes"], ["no"]]
    serializer = URLSafeTimedSerializer(
        email_settings["NEWSLETTER_SECRET_KEY"], salt="azibodin-video-newsletter"
    )
    for href in hrefs:
        assert href.startswith(f"{email_settings['NEWSLETTER_BASE_URL']}/newsletter-response?")
        token = serializer.loads(parse_qs(urlsplit(href).query)["token"][0], max_age=90 * 86400)
        assert token == {
            "email": "ali@example.tn",
            "campaign": CAMPAIGN,
            "nonce": idempotency_key("ali@example.tn")[:16],
        }


def test_links_are_html_escaped() -> None:
    body = build_invitation("ali@example.tn").html
    assert "&amp;answer=yes" in body
    assert "&answer=" not in body


@pytest.mark.parametrize("setting", ["NEWSLETTER_BASE_URL", "NEWSLETTER_SECRET_KEY"])
def test_missing_setting_is_a_config_error(
    unset_setting: Callable[[str], None], setting: str
) -> None:
    unset_setting(setting)
    with pytest.raises(EmailConfigError, match=setting):
        build_invitation("ali@example.tn")
