"""Technical tests of app.core.web_page: the IP rule and the fetch guards not pinned by the
acceptance suite (relative redirects, IPv6 forms, errors, decoding). No real network: names
resolve through `FakeWeb.resolve`, pages are served below httpx's default transport."""

import httpx
import pytest

from app.core import web_page
from app.core.web_page import HttpxPageFetcher, is_public_ip
from tests.fakes import FakeWeb

PUBLIC = "93.184.215.14"


@pytest.mark.parametrize(
    "address",
    [
        "10.1.2.3", "172.16.0.1", "192.168.0.1", "127.0.0.1", "0.0.0.0", "169.254.169.254",
        "100.64.0.1", "224.0.0.1", "239.1.2.3", "240.0.0.1", "255.255.255.255",
        "::1", "::", "fe80::1", "fc00::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
        "2002:a00:1::", "2001:0:4136:e378:8000:63bf:f5ff:fffe", "fe80::1%eth0", "not-an-ip",
    ],
)
def test_non_public_addresses_are_refused(address: str) -> None:
    assert not is_public_ip(address)


@pytest.mark.parametrize("address", [PUBLIC, "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses_are_accepted(address: str) -> None:
    assert is_public_ip(address)


@pytest.fixture
def web(real_web: FakeWeb) -> FakeWeb:
    real_web.hosts["site.example"] = [PUBLIC]
    return real_web


async def test_a_relative_redirect_is_resolved_against_the_page_and_followed(web: FakeWeb) -> None:
    web.routes["https://site.example/a"] = lambda: httpx.Response(302, headers={"location": "/b"})
    web.page("https://site.example/b", "<p>ok</p>")

    assert await HttpxPageFetcher().fetch("https://site.example/a") == "<p>ok</p>"


async def test_an_ipv6_literal_of_loopback_is_never_requested(web: FakeWeb) -> None:
    web.page("http://[::1]/x", "secret")

    assert await HttpxPageFetcher().fetch("http://[::1]/x") is None
    assert web.requested == []


@pytest.mark.parametrize("url", ["https://unknown.example/", "not a url", "https:///x", ""])
async def test_unresolvable_or_malformed_urls_give_none(web: FakeWeb, url: str) -> None:
    assert await HttpxPageFetcher().fetch(url) is None
    assert web.requested == []


async def test_an_error_status_gives_none(web: FakeWeb) -> None:
    assert await HttpxPageFetcher().fetch("https://site.example/missing") is None


async def test_a_redirect_without_location_gives_none(web: FakeWeb) -> None:
    web.routes["https://site.example/a"] = lambda: httpx.Response(302)

    assert await HttpxPageFetcher().fetch("https://site.example/a") is None


async def test_a_page_of_exactly_two_mebibytes_is_read(web: FakeWeb) -> None:
    web.big_page("https://site.example/big", "<p>a@b.example</p>", size=web_page.MAX_BYTES)

    text = await HttpxPageFetcher().fetch("https://site.example/big")

    assert text is not None and text.startswith("<p>a@b.example</p>")


async def test_the_declared_charset_is_used_and_bad_bytes_are_replaced(web: FakeWeb) -> None:
    web.routes["https://site.example/latin"] = lambda: httpx.Response(
        200, headers={"content-type": "text/html; charset=iso-8859-1"}, content="é".encode("latin-1")
    )
    web.routes["https://site.example/bad"] = lambda: httpx.Response(
        200, headers={"content-type": "text/html; charset=nope"}, content=b"a\xffb"
    )

    assert await HttpxPageFetcher().fetch("https://site.example/latin") == "é"
    assert await HttpxPageFetcher().fetch("https://site.example/bad") == "a�b"


async def test_a_raising_resolver_or_transport_gives_none(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> httpx.Response:
        raise httpx.ConnectError("down")

    web.routes["https://site.example/down"] = broken

    assert await HttpxPageFetcher().fetch("https://site.example/down") is None


async def test_logs_never_hold_the_url(web: FakeWeb, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG", logger="app.core.web_page")
    web.page("https://site.example/secret-path", "x")

    await HttpxPageFetcher().fetch("https://site.example/secret-path")
    await HttpxPageFetcher().fetch("http://10.0.0.1/secret-path")

    logs = "\n".join(record.getMessage() + str(vars(record)) for record in caplog.records)
    assert "secret-path" not in logs and "site.example" not in logs and caplog.records


async def test_an_idn_host_is_resolved_in_the_form_httpx_connects_to(web: FakeWeb) -> None:
    """`faß.de` is `fass.de` in IDNA 2003 but `xn--fa-hia.de` in IDNA 2008 (httpx): the name
    checked is the one requested."""
    web.hosts["xn--fa-hia.de"] = [PUBLIC]
    web.hosts["fass.de"] = ["10.0.0.1"]
    web.page("https://xn--fa-hia.de/contact", "<p>ok</p>")

    assert await HttpxPageFetcher().fetch("https://faß.de/contact") == "<p>ok</p>"
    assert web.resolved == ["xn--fa-hia.de"]


async def test_an_idn_redirect_hop_is_checked_in_its_ascii_form(web: FakeWeb) -> None:
    web.hosts["xn--fa-hia.de"] = ["10.0.0.1"]
    web.hosts["fass.de"] = [PUBLIC]
    web.routes["https://site.example/a"] = lambda: httpx.Response(  # a UTF-8 Location header
        302, headers=[(b"location", "https://faß.de/contact".encode())]
    )
    web.page("https://xn--fa-hia.de/contact", "secret")

    assert await HttpxPageFetcher().fetch("https://site.example/a") is None
    assert web.resolved == ["site.example", "xn--fa-hia.de"]
    assert web.requested == ["https://site.example/a"]


async def test_no_compression_is_asked_for(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str | None] = []
    serve = web.serve

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("accept-encoding"))
        return serve(request)

    monkeypatch.setattr(web, "serve", recording)
    web.page("https://site.example/p", "x")

    await HttpxPageFetcher().fetch("https://site.example/p")

    assert seen == ["identity"]
