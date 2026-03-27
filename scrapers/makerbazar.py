"""
MakerBazar.in scraper — Shopify store.
Incremental: uses products.json?updated_at_min=<ISO> when self.since is set.
Full scrape: parses product URLs from sitemaps.
"""

import re
import logging
from html.parser import HTMLParser
from xml.etree import ElementTree

import anti_bot
from anti_bot import TokenBucket
from scrapers.base import BaseScraper
from tqdm import tqdm

log = logging.getLogger(__name__)
log.setLevel(logging.ERROR)

SITEMAPS = [
    "https://makerbazar.in/sitemap_products_1.xml?from=1991288225888&to=8450970386672",
    "https://makerbazar.in/sitemap_products_2.xml?from=8450981069040&to=9886840193264",
]
PRODUCTS_JSON_URL = "https://www.makerbazar.in/products.json"

REFERERS = [
    "https://makerbazar.in/",
    "https://makerbazar.in/collections/all",
    "https://www.google.com/",
]

_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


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


class MakerBazarScraper(BaseScraper):
    source     = "makerbazar.in"
    workers    = 4
    rate_limit = 2.0

    def __init__(self):
        self._bucket   = TokenBucket(self.rate_limit)
        self._urls: list[str] = []          # used in full-scrape mode
        self._products: list[dict] = []     # used in incremental mode

    def _get(self, url: str, params=None):
        return anti_bot.get(url, params=params, bucket=self._bucket, referers=REFERERS)

    # ── Full scrape: collect URLs from sitemaps ───────────────────────────────

    def _parse_sitemap(self, sitemap_url: str) -> list[str]:
        resp = self._get(sitemap_url)
        root = ElementTree.fromstring(resp.text)
        return [
            loc.text.strip()
            for loc in root.findall(".//sm:loc", _NS)
            if loc.text and "/products/" in loc.text
        ]

    # ── Incremental: fetch all updated products via products.json pagination ──

    def _fetch_updated_products(self) -> list[dict]:
        since_str = self.since.strftime("%Y-%m-%dT%H:%M:%S%z") if self.since else None
        products  = []
        page      = 1
        while True:
            params: dict = {"limit": 250, "page": page}
            if since_str:
                params["updated_at_min"] = since_str
            resp = self._get(PRODUCTS_JSON_URL, params=params)
            batch = resp.json().get("products", [])
            if not batch:
                break
            products.extend(batch)
            if len(batch) < 250:
                break
            page += 1
        return products

    # ── total_pages ───────────────────────────────────────────────────────────

    def total_pages(self) -> tuple[int, int]:
        if self.since:
            # Incremental: load all updated products upfront
            tqdm.write(f"[makerbazar] Incremental fetch since {self.since.isoformat()}...")
            self._products = self._fetch_updated_products()
            total = len(self._products)
            tqdm.write(f"[makerbazar] {total} products updated since last run.")
            return total, total
        else:
            # Full scrape via sitemaps
            for sitemap in SITEMAPS:
                self._urls.extend(self._parse_sitemap(sitemap))
            total = len(self._urls)
            return total, total

    # ── fetch_page ────────────────────────────────────────────────────────────

    def fetch_page(self, index: int) -> tuple[list[dict], list[dict]]:
        if self.since:
            return self._transform(self._products[index - 1], "")
        else:
            url      = self._urls[index - 1]
            json_url = url.rstrip("/") + ".js"
            resp     = self._get(json_url)
            return self._transform(resp.json(), url)

    def _transform(self, p: dict, product_url: str) -> tuple[list[dict], list[dict]]:
        variants = p.get("variants", [])

        def to_rupees(val) -> float | None:
            return round(val / 100, 2) if val else None

        prices = [
            to_rupees(v["compare_at_price"]) if v.get("compare_at_price") else to_rupees(v["price"])
            for v in variants if v.get("price") is not None
        ]
        base_price = min(prices) if prices else None

        categories = p.get("tags", [])[:5]
        has_real_variants = not (len(variants) == 1 and variants[0].get("title") == "Default Title")
        source_id = str(p["id"])

        # Build product URL — products.json gives handle, .js gives url
        if not product_url:
            handle = p.get("handle", "")
            product_url = f"https://makerbazar.in/products/{handle}" if handle else ""

        variant_rows = [
            {
                "_product_source_id": source_id,
                "source_id":          str(v["id"]),
                "title":              v.get("title", ""),
                "sku":                v.get("sku") or None,
                "price":              to_rupees(v["compare_at_price"]) if v.get("compare_at_price") else to_rupees(v.get("price")),
                "is_available":       v.get("available", False),
                "attributes":         {},
            }
            for v in variants
        ] if has_real_variants else []

        product_rows = [{
            "source":       self.source,
            "source_id":    source_id,
            "product_name": _strip_html(p.get("title", "")),
            "description":  _strip_html(p.get("body_html") or p.get("description", "")),
            "price":        base_price,
            "product_url":  "https://makerbazar.in" + p["url"] if p.get("url") else product_url,
            "categories":   categories,
            "brand":        p.get("vendor") or None,
            "is_in_stock":  p.get("available", False),
            "raw_data":     {"published_at": p.get("published_at")},
        }]

        return product_rows, variant_rows
