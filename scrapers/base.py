"""
Base class for all site scrapers.
Each scraper must implement `total_pages` and `fetch_page`.
"""

from abc import ABC, abstractmethod
from datetime import datetime


class BaseScraper(ABC):
    """
    Contract every site-specific scraper must fulfil.

    Attributes:
        source      Human-readable source name stored in DB rows.
        workers     Number of concurrent fetch threads.
        rate_limit  Max requests/second for this site's token bucket.
    """

    source:     str = "unknown"
    workers:    int = 4
    rate_limit: float = 2.0

    # Set by orchestrator before total_pages() is called
    since:       datetime | None = None   # incremental cutoff (None = full scrape)
    url_hashes:  dict[str, str]  = {}     # {url_or_source_id: content_hash} from DB

    @abstractmethod
    def total_pages(self) -> tuple[int, int]:
        """
        Return (total_products, total_pages).
        Called once before the thread pool starts.
        """
        ...

    @abstractmethod
    def fetch_page(self, page: int) -> list[dict]:
        """
        Fetch a single page and return a list of normalized row dicts.
        Each dict must match the `scraped_data` table schema.
        """
        ...
