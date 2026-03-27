"""
Sunrom.com scraper — custom e-commerce platform.
Pipeline:
  1. Fetch https://www.sunrom.com/sitemap.xml → extract all /p/ product URLs
  2. Fetch each product page → parse HTML
  3. Transform → scraped_data row (quantity pricing in raw_data)
"""

import re
import logging
import hashlib
from html.parser import HTMLParser
from xml.etree import ElementTree

from bs4 import BeautifulSoup
from tqdm import tqdm

import anti_bot
from anti_bot import TokenBucket
from scrapers.base import BaseScraper

log = logging.getLogger(__name__)
log.setLevel(logging.ERROR)

SITEMAP_URL = "https://www.sunrom.com/sitemap.xml"
BASE_URL    = "https://www.sunrom.com"

REFERERS = [
    "https://www.sunrom.com/",
    "https://www.sunrom.com/c/products",
    "https://www.google.com/",
]

_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def _content_hash(row: dict) -> str:
    key = f"{row.get('product_name')}|{row.get('price')}|{row.get('is_in_stock')}"
    return hashlib.md5(key.encode()).hexdigest()


def _parse_price(text: str) -> float | None:
    """Extract price from strings like 'Rs.12.25/-' or 'Rs.2,550.00/-'."""
    m = re.search(r"Rs\.([\d,]+(?:\.\d+)?)", text)
    if not m:
        return None
    return float(m.group(1).replace(",", ""))

# ── HTML stripping ─────────────────────────────────────────────────────────────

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

# ── Scraper ────────────────────────────────────────────────────────────────────

class SunromScraper(BaseScraper):
    source     = "sunrom.com"
    workers    = 4
    rate_limit = 2.0

    def __init__(self):
        self._bucket = TokenBucket(self.rate_limit)
        self._urls: list[str] = []

    def _get(self, url: str, params=None):
        return anti_bot.get(url, params=params, bucket=self._bucket, referers=REFERERS)

    # ── Step 1: parse sitemap ─────────────────────────────────────────────────

    def total_pages(self) -> tuple[int, int]:
        tqdm.write("[sunrom] Fetching sitemap...")
        resp = self._get(SITEMAP_URL)
        root = ElementTree.fromstring(resp.content)

        self._urls = [
            loc.text.strip()
            for loc in root.findall(".//sm:loc", _NS)
            if loc.text and "/p/" in loc.text
        ]

        tqdm.write(f"[sunrom] Found {len(self._urls)} product URLs in sitemap.")
        return len(self._urls), len(self._urls)

    # ── Step 2: fetch & parse one product page ────────────────────────────────

    def fetch_page(self, index: int) -> tuple[list[dict], list[dict]]:
        url  = self._urls[index - 1]
        resp = self._get(url)
        soup = BeautifulSoup(resp.text, "html.parser")
        rows = self._transform(soup, url)
        if rows and self.url_hashes.get(url):
            if _content_hash(rows[0]) == self.url_hashes[url]:
                return [], []   # unchanged
        return rows, []

    def _transform(self, soup: BeautifulSoup, product_url: str) -> list[dict]:
        # ── Product code / source_id ──────────────────────────────────────────
        # "Product Code 7982" inside panel-heading h4
        source_id = None
        heading = soup.select_one("div.panel-primary div.panel-heading h4")
        if heading:
            m = re.search(r"Product Code\s+(\d+)", heading.get_text())
            if m:
                source_id = m.group(1)

        if source_id is None:
            # fallback: gen-c2 cell next to "Sunrom Product Code for Ordering:"
            for row in soup.select("div.gen div.row"):
                c1 = row.select_one("div.gen-c1")
                c2 = row.select_one("div.gen-c2")
                if c1 and "Product Code" in c1.get_text():
                    source_id = c2.get_text(strip=True) if c2 else None
                    break

        if source_id is None:
            raise ValueError(f"Could not find product code on {product_url}")

        # ── Title ─────────────────────────────────────────────────────────────
        # First h1 in the content area (not inside panel-title)
        title = ""
        for h1 in soup.find_all("h1"):
            if not h1.find_parent(class_="panel-title"):
                title = h1.get_text(strip=True)
                break

        # ── Short description ─────────────────────────────────────────────────
        desc_el = soup.select_one("p.product-short-details")
        description = desc_el.get_text(strip=True) if desc_el else ""

        # ── Price (base / 1-unit price) ───────────────────────────────────────
        price = None
        price_el = soup.select_one("span.label-product.label-green")
        if price_el:
            price = _parse_price(price_el.get_text())

        # ── Stock ─────────────────────────────────────────────────────────────
        is_in_stock = False
        leadtime_el = soup.select_one("div.leadtime")
        if leadtime_el:
            stock_b = leadtime_el.find("b")
            if stock_b:
                try:
                    is_in_stock = int(stock_b.get_text(strip=True)) > 0
                except ValueError:
                    pass

        # ── Quantity / tiered pricing ─────────────────────────────────────────
        price_tiers = []
        qty_panel = soup.select_one("div.panel.panel-default div.panel-body")
        if qty_panel:
            rows = qty_panel.select("div.row")
            for row in rows:
                cols = row.select("div[class*='col-xs-6']")
                if len(cols) < 2:
                    continue
                qty_text   = cols[0].get_text(strip=True).rstrip(":")
                price_text = cols[1].get_text(strip=True)

                # Skip header row
                if "quantity" in qty_text.lower() or "price" in price_text.lower():
                    continue

                price_m = _parse_price(price_text)
                if price_m is None:
                    continue
                tier_price = price_m

                # Parse qty: "1-49", "50-99", "1000+"
                range_m = re.match(r"(\d+)-(\d+)", qty_text)
                above_m = re.match(r"(\d+)\+", qty_text)

                if range_m:
                    price_tiers.append({
                        "min_qty": int(range_m.group(1)),
                        "max_qty": int(range_m.group(2)),
                        "price":   tier_price,
                    })
                elif above_m:
                    price_tiers.append({
                        "min_qty": int(above_m.group(1)),
                        "max_qty": None,
                        "price":   tier_price,
                    })

        # Use lowest tier price as base if panel-footer price wasn't found
        if price is None and price_tiers:
            price = price_tiers[0]["price"]

        # ── Categories from breadcrumb ────────────────────────────────────────
        # Skip home icon (no text) and "All Products"
        categories = []
        for li in soup.select("ul.breadcrumb li"):
            a = li.find("a")
            if not a:
                continue
            # strip badge spans before reading text
            for badge in a.find_all("span", class_="badge"):
                badge.decompose()
            text = a.get_text(strip=True)
            if text and text.lower() not in ("all products",):
                categories.append(text)

        # ── raw_data ──────────────────────────────────────────────────────────
        raw_data = {}
        if price_tiers:
            raw_data["price_tiers"] = price_tiers

        return [{
            "source":       self.source,
            "source_id":    source_id,
            "product_name": title,
            "sku":          source_id,   # Sunrom uses product code as SKU
            "brand":        None,
            "description":  description,
            "price":        price,
            "product_url":  product_url,
            "categories":   categories,
            "is_in_stock":  is_in_stock,
            "raw_data":     raw_data,
        }]
