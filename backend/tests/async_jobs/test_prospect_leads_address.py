"""Technical tests of the address check of the prospect_leads handler."""

import pytest

from app.async_jobs.prospect_leads import _is_valid_address


@pytest.mark.parametrize(
    "address",
    ["contact@societe.tn", "a.b-c+d@mail.example.com.tn", "x@y.z"],
)
def test_valid_addresses(address: str) -> None:
    assert _is_valid_address(address)


@pytest.mark.parametrize(
    "address",
    [
        "",
        "no-at.example.tn",
        "a@b@c.tn",
        "@societe.tn",
        "contact@societetn",
        "contact@.societe.tn",
        "contact@societe.tn.",
        "con tact@societe.tn",
        "contact\t@societe.tn",
        "contact@soc\nete.tn",
        "contact @societe.tn",
        "a@b.tn,c@d.tn",
        "a@b.tn;c@d.tn",
        "a@b.tn/c",
    ],
)
def test_invalid_addresses(address: str) -> None:
    assert not _is_valid_address(address)
