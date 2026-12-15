"""
Fetching of a web page's text, behind the `PageFetcher` interface.

    from ..core.web_page import get_page_fetcher

    text = await get_page_fetcher().fetch(url)      # None: refused, unreachable or failed

`fetch` never raises: any refusal or error gives None. URLs passed to it may be untrusted (for
example a page cited by an AI), so an implementation must refuse what is not safe to fetch.

Call `get_page_fetcher()` at the time of the fetch (not once at import), so that tests can replace
it.

Current implementation: `RefusingPageFetcher`, which fetches nothing and answers None for every
URL. It is a placeholder, to be replaced by the HTTP implementation (http(s) only, every resolved
IP public and checked again on each redirect, 3 redirects at most, 2 MB and 10 s limits).
"""

import logging
from functools import lru_cache
from typing import Protocol

logger = logging.getLogger(__name__)


class PageFetcher(Protocol):
    """Fetches the text of a web page."""

    async def fetch(self, url: str) -> str | None:
        """Return the page's text, or None if it is refused, unreachable or fails. Never raises."""
        ...


class RefusingPageFetcher:
    """Placeholder fetcher: refuses every URL (answers None), so no page is ever trusted."""

    async def fetch(self, url: str) -> str | None:
        """Return None: no page is fetched."""
        logger.info("Page not fetched: no page fetcher is configured")
        return None


@lru_cache(maxsize=1)
def get_page_fetcher() -> PageFetcher:
    """Return the app's page fetcher, built once on first call."""
    return RefusingPageFetcher()
