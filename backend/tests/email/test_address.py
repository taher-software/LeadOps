"""Technical tests of the shared address check (`app.email.is_valid_address`)."""

import pytest

from app.email import is_valid_address


@pytest.mark.parametrize(
    "address",
    ["contact@societe.tn", "a.b-c+d@mail.example.com.tn", "x@y.z"],
)
def test_valid_addresses(address: str) -> None:
    assert is_valid_address(address)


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
    assert not is_valid_address(address)
