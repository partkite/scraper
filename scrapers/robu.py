"""
Robu.in scraper — WooCommerce Store API.
Incremental: uses ?modified_after=<ISO timestamp> when self.since is set.
"""

import re
import logging
from html.parser import HTMLParser

import anti_bot
from anti_bot import TokenBucket
from scrapers.base import BaseScraper

log = logging.getLogger(__name__)
log.setLevel(logging.ERROR)

BASE_URL = "https://robu.in/wp-json/wc/store/products"
PER_PAGE = 100

REFERERS = [
    "https://robu.in/",
    "https://robu.in/product-category/",
    "https://robu.in/?s=arduino",
    "https://www.google.com/",
]

class _HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts = []

    def handle_data(self, data):
        self._parts.append(data)

    def get_text(self):
        return " ".join(self._parts).strip()


def _strip_html(html: str) -> str:
    if not html:
        return ""
    s = _HTMLStripper()
    s.feed(html)
    return re.sub(r"\s+", " ", s.get_text()).strip()


class RobuScraper(BaseScraper):
    source     = "robu.in"
    workers    = 4
    rate_limit = 2.0

    def __init__(self):
        self._bucket = TokenBucket(self.rate_limit)

    def _get(self, url: str, params: dict | None = None):
        return anti_bot.get(url, params=params, bucket=self._bucket, referers=REFERERS)

    def _base_params(self) -> dict:
        params: dict = {"per_page": 1, "page": 1}
        if self.since:
            params["modified_after"] = self.since.strftime("%Y-%m-%dT%H:%M:%S")
        return params

    def total_pages(self) -> tuple[int, int]:
        params = self._base_params()
        resp   = self._get(BASE_URL, params=params)
        total  = int(resp.headers.get("X-WP-Total", 0))
        pages  = -(-total // PER_PAGE)
        return total, pages

    def fetch_page(self, page: int) -> list[dict]:
        params = {**self._base_params(), "per_page": PER_PAGE, "page": page}
        resp     = self._get(BASE_URL, params=params)
        products = resp.json()
        rows     = []
        for p in products:
            try:
                rows.append(self._transform(p))
            except Exception as exc:
                log.warning("Skipping product %s: %s", p.get("id"), exc)
        return rows

    def _transform(self, product: dict) -> dict:
        prices  = product.get("prices", {})
        minor   = int(prices.get("currency_minor_unit", 2))
        divisor = 10 ** minor

        price_range = prices.get("price_range")
        if price_range:
            price = int(price_range.get("min_amount", 0)) / divisor
        else:
            price = int(prices.get("price", 0)) / divisor

        categories = [c["name"] for c in product.get("categories", [])]

        # Extract attributes: [{name, terms: [{name}]}] → {"Capacitance:": "100µF", ...}
        attributes: dict[str, str] = {}
        for attr in product.get("attributes", []):
            attr_name = attr.get("name", "").strip()
            terms = attr.get("terms", [])
            if attr_name and terms:
                attributes[attr_name] = ", ".join(t["name"] for t in terms if t.get("name"))

        raw_data: dict = {}
        if attributes:
            raw_data["attributes"] = attributes

        return {
            "source":       self.source,
            "source_id":    str(product["id"]),
            "product_name": _strip_html(product.get("name", "")),
            "description":  _strip_html(
                product.get("description") or product.get("short_description", "")
            ),
            "price":        price,
            "product_url":  product.get("permalink", ""),
            "categories":   categories,
            "is_in_stock":  product.get("is_in_stock", False),
            "raw_data":     raw_data,
        }
