"""
Fetching of a web page's text, behind the `PageFetcher` interface.

    from ..core.web_page import get_page_fetcher

    text = await get_page_fetcher().fetch(url)      # None: refused, unreachable or failed

`fetch` never raises: any refusal or error gives None. URLs passed to it may be untrusted (for
example a page cited by an AI), so the fetcher refuses what is not safe to fetch.

Call `get_page_fetcher()` at the time of the fetch (not once at import), so that tests can replace
it.

Implementation: `HttpxPageFetcher`, a GET through httpx with these guards (server-side request
forgery and resource limits):
    - `http` and `https` URLs only, with a host;
    - the host (a name or an IP literal), in the ASCII form httpx connects to (an
      internationalized name as punycode), is resolved by `resolve`, and every IP it resolves to
      must be a global address: private, loopback, link-local (cloud metadata 169.254.169.254
      included), multicast, reserved, unspecified and shared addresses are refused, as are IPv6
      addresses embedding one of them (IPv4-mapped, 6to4, Teredo). One bad IP among good ones is
      a refusal;
    - redirects are followed by hand, 3 at most, each target checked as above before it is
      requested;
    - no compression is asked for (`accept-encoding: identity`);
    - the body is read as a stream and refused beyond `MAX_BYTES` (2 MiB) read, whatever the
      `Content-Length` says; `TIMEOUT` (10 s) bounds the whole fetch, redirects included;
    - the text is decoded with the charset the server declares (UTF-8 otherwise), invalid bytes
      replaced.
The connection is not pinned to the checked IP: httpx resolves the name again when it connects,
so a DNS answer that changes between the check and the request (DNS rebinding) is not caught.
Environment proxies and `.netrc` are ignored (`trust_env=False`).

Logs give the outcome only, never the URL, the host or the page.
"""

import asyncio
import codecs
import ipaddress
import logging
import socket
from functools import lru_cache
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)

# Limits of one fetch.
MAX_REDIRECTS = 3
MAX_BYTES = 2 * 1024 * 1024
TIMEOUT = 10.0

SCHEMES = frozenset({"http", "https"})
USER_AGENT = "Mozilla/5.0 (compatible; page-check/1.0)"

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class PageFetcher(Protocol):
    """Fetches the text of a web page."""

    async def fetch(self, url: str) -> str | None:
        """Return the page's text, or None if it is refused, unreachable or fails. Never raises."""
        ...


class _Refused(Exception):
    """A fetch refused by a guard; the message is the reason logged (never the URL)."""


async def resolve(host: str) -> list[str]:
    """Return the IP addresses `host` resolves to (an IP literal resolves to itself).

    Looked up as a module global at fetch time, so tests can replace it.

    Raises:
        OSError: If the name does not resolve.
    """
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, None, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def is_public_ip(address: str) -> bool:
    """True if `address` is a global unicast IP, and so is any IPv4 address it embeds."""
    try:
        ip: IPAddress = ipaddress.ip_address(address)
    except ValueError:
        return False
    embedded: list[IPAddress] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id:
            return False
        embedded += [
            found for found in (ip.ipv4_mapped, ip.sixtofour, ip.teredo and ip.teredo[1])
            if found
        ]
    return all(
        candidate.is_global
        and not (
            candidate.is_private or candidate.is_loopback or candidate.is_link_local
            or candidate.is_multicast or candidate.is_reserved or candidate.is_unspecified
        )
        for candidate in embedded
    )


async def _check(url: httpx.URL) -> None:
    """Refuse a URL that is not http(s) or whose host is, or resolves to, a non-public IP."""
    if url.scheme not in SCHEMES:
        raise _Refused("scheme")
    # The host as httpx sends and resolves it (IDNA 2008, punycode), not its unicode form.
    host = url.raw_host.decode("ascii")
    if not host:
        raise _Refused("no_host")
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = await resolve(host)
        except OSError:
            raise _Refused("unresolved") from None
    if not addresses or not all(is_public_ip(address) for address in addresses):
        raise _Refused("non_public_ip")


def _decode(content: bytes, charset: str | None) -> str:
    """The body as text, with the declared charset if known, else UTF-8; bad bytes replaced."""
    encoding = "utf-8"
    if charset:
        try:
            encoding = codecs.lookup(charset).name
        except LookupError:
            pass
    return content.decode(encoding, errors="replace")


class HttpxPageFetcher:
    """Fetches a page over HTTP(S) with the guards described in this module."""

    async def fetch(self, url: str) -> str | None:
        """Return the page's text, or None if it is refused, unreachable or fails. Never raises."""
        try:
            async with asyncio.timeout(TIMEOUT):
                text = await self._fetch(url)
        except _Refused as refused:
            logger.info("Page not fetched", extra={"outcome": "refused", "reason": str(refused)})
            return None
        except TimeoutError:
            logger.info("Page not fetched", extra={"outcome": "timeout"})
            return None
        except Exception as error:  # noqa: BLE001  never raise: a page not read is not trusted
            logger.info(
                "Page not fetched", extra={"outcome": "error", "error": type(error).__name__}
            )
            return None
        logger.info("Page fetched", extra={"outcome": "ok", "chars": len(text)})
        return text

    async def _fetch(self, url: str) -> str:
        """Fetch with the guards; raises `_Refused` or any transport error."""
        target = httpx.URL(url)
        async with httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=TIMEOUT,
            headers={
                "user-agent": USER_AGENT,
                "accept": "text/html,text/plain;q=0.9,*/*;q=0.1",
                "accept-encoding": "identity",
            },
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                await _check(target)
                async with client.stream("GET", target) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise _Refused("redirect_without_location")
                        target = target.join(location)
                        continue
                    if not response.is_success:
                        raise _Refused(f"status_{response.status_code}")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise _Refused("too_large")
                    return _decode(bytes(body), response.charset_encoding)
            raise _Refused("too_many_redirects")


@lru_cache(maxsize=1)
def get_page_fetcher() -> PageFetcher:
    """Return the app's page fetcher, built once on first call."""
    return HttpxPageFetcher()
