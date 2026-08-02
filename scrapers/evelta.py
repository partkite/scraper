"""
Evelta.com scraper — BigCommerce store.
Pipeline:
  1. Fetch https://evelta.com/sitemap/categories → extract main category links
     (li.navPage-subMenu-item-parent > a)
  2. For each category: fetch once → parse total item count from
     span.category__title-count "(Showing N of TOTAL)"
  3. Re-fetch category with ?limit=TOTAL → collect all product URLs
     (a.card-figure-link)
  4. Fetch each product page → parse BCData JSON + HTML selectors
  5. Transform → scraped_data row (with price_tiers in raw_data)
     No product_variants for BigCommerce (single SKU per product page)
"""

import re
import json
import logging
import os
import hashlib
from html.parser import HTMLParser

from bs4 import BeautifulSoup

import anti_bot
from anti_bot import TokenBucket
from scrapers.base import BaseScraper
from tqdm import tqdm

log = logging.getLogger(__name__)
log.setLevel(logging.ERROR)

CATEGORIES_URL  = "https://evelta.com/sitemap/categories"
CACHE_FILE      = "evelta-product-urls.json"

REFERERS = [
    "https://evelta.com/",
    "https://evelta.com/integrated-circuits-ics/",
    "https://www.google.com/",
]


def _content_hash(row: dict) -> str:
    """Fast hash of fields most likely to change between scrapes."""
    key = f"{row.get('product_name')}|{row.get('price')}|{row.get('is_in_stock')}"
    return hashlib.md5(key.encode()).hexdigest()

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

class EveltaScraper(BaseScraper):
    source     = "evelta.com"
    workers    = 3          # be gentle — BigCommerce is more sensitive
    rate_limit = 1.5

    def __init__(self):
        self._bucket = TokenBucket(self.rate_limit)
        self._urls: list[tuple[str, str]] = []  # (product_url, category_name)

    def _get(self, url: str, params=None):
        return anti_bot.get(url, params=params, bucket=self._bucket, referers=REFERERS)

    # ── Step 1: collect category links ────────────────────────────────────────

    def _get_category_links(self) -> list[tuple[str, str]]:
        resp = self._get(CATEGORIES_URL)
        soup = BeautifulSoup(resp.text, "html.parser")

        # Structure:
        #   #navPages-viewAll > ul > li.navPage-subMenu-item-child  ← top-level category
        #     > div.navPage-subMenu > ul > li.navPage-subMenu-item-parent > a  ← "All X" link
        #
        # We only want the first navPage-subMenu-item-parent inside each
        # top-level navPage-subMenu-item-child — NOT any deeper nested ones.

        links = []
        top_level_menu = soup.select_one("#navPages-viewAll > ul.navPage-subMenu-list")
        if not top_level_menu:
            return links

        for top_li in top_level_menu.find_all("li", class_="navPage-subMenu-item-child", recursive=False):
            # The immediate sub-menu div inside this top-level item
            sub_menu = top_li.find("div", class_="navPage-subMenu", recursive=False)
            if not sub_menu:
                continue
            # First navPage-subMenu-item-parent in that sub-menu = "All X" link
            parent_li = sub_menu.find("li", class_="navPage-subMenu-item-parent")
            if not parent_li:
                continue
            a = parent_li.find("a")
            if a and a.get("href"):
                # Category name from the top-level anchor (e.g. "Integrated Circuits")
                top_a = top_li.find("a", recursive=False)
                cat_name = top_a.get_text(strip=True) if top_a else a.get_text(strip=True)
                links.append((a["href"].strip(), cat_name))

        return links

    # ── Step 2+3: collect all product URLs for a category ─────────────────────

    def _get_product_urls_for_category(self, cat_url: str, cat_name: str) -> list[tuple[str, str]]:
        # First fetch — get total count
        resp = self._get(cat_url)
        soup = BeautifulSoup(resp.text, "html.parser")

        count_el = soup.select_one("span.category__title-count")
        if not count_el:
            return []

        m = re.search(r"of\s+([\d,]+)", count_el.get_text())
        if not m:
            return []
        total = int(m.group(1).replace(",", ""))

        if total == 0:
            return []

        # Second fetch — load all products at once
        resp2 = self._get(cat_url, params={"limit": total})
        soup2 = BeautifulSoup(resp2.text, "html.parser")

        urls = []
        for a in soup2.select("a.card-figure-link"):
            href = a.get("href", "").strip()
            if href:
                urls.append((href, cat_name))
        return urls

    # ── total_pages: collect all product URLs across all categories ───────────

    def total_pages(self) -> tuple[int, int]:
        # ── Load from cache if available ──────────────────────────────────────
        if os.path.exists(CACHE_FILE):
            with open(CACHE_FILE) as f:
                self._urls = [tuple(item) for item in json.load(f)]
            tqdm.write(f"[evelta] Loaded {len(self._urls)} product URLs from cache ({CACHE_FILE}).")
            return len(self._urls), len(self._urls)

        # ── Full discovery ────────────────────────────────────────────────────
        tqdm.write("[evelta] Fetching category list...")
        cat_links = self._get_category_links()
        tqdm.write(f"[evelta] Found {len(cat_links)} categories — collecting product URLs...")

        seen = set()
        for i, (cat_url, cat_name) in enumerate(cat_links, 1):
            try:
                pairs = self._get_product_urls_for_category(cat_url, cat_name)
                new   = [(u, c) for u, c in pairs if u not in seen]
                seen.update(u for u, _ in new)
                self._urls.extend(new)
                tqdm.write(f"[evelta] ({i}/{len(cat_links)}) {cat_name} — {len(pairs)} products ({len(new)} new, {len(seen)} total)")
            except Exception as exc:
                log.error("[evelta] Failed to collect category %s: %s", cat_url, exc)

        total = len(self._urls)
        tqdm.write(f"[evelta] Discovery complete — {total} unique products queued.")

        # ── Save to cache ─────────────────────────────────────────────────────
        with open(CACHE_FILE, "w") as f:
            json.dump(self._urls, f, indent=2)
        tqdm.write(f"[evelta] Product URLs cached to {CACHE_FILE}.")

        return total, total

    # ── Step 4+5: fetch and parse one product page ────────────────────────────

    def fetch_page(self, index: int) -> tuple[list[dict], list[dict]]:
        url, category = self._urls[index - 1]

        # Hash check — skip if content unchanged since last run
        if self.url_hashes.get(url):
            resp = self._get(url)
            soup = BeautifulSoup(resp.text, "html.parser")
            rows = self._transform(soup, url, category)
            if rows:
                new_hash = _content_hash(rows[0])
                if new_hash == self.url_hashes.get(url):
                    return [], []   # unchanged — skip DB write
            return rows, []

        resp = self._get(url)
        soup = BeautifulSoup(resp.text, "html.parser")
        return self._transform(soup, url, category), []

    def _transform(self, soup: BeautifulSoup, product_url: str, category: str) -> list[dict]:
        # ── Product ID from hidden input ──────────────────────────────────────
        pid_el = soup.find("input", {"name": "product_id"})
        source_id = pid_el["value"].strip() if pid_el else None

        # ── BCData JSON (sku, mpn, instock, base price) ───────────────────────
        bc_data = {}
        for script in soup.find_all("script"):
            text = script.string or ""
            if "BCData" in text and "product_attributes" in text:
                m = re.search(r"var BCData\s*=\s*(\{.*?\});", text, re.DOTALL)
                if m:
                    try:
                        bc_data = json.loads(m.group(1))
                    except json.JSONDecodeError:
                        pass
                break

        attrs     = bc_data.get("product_attributes", {})
        sku       = attrs.get("sku") or None
        mpn       = attrs.get("mpn") or None
        is_in_stock = bool(attrs.get("instock", False))

        # Base price (ex. GST) from BCData
        base_price = None
        price_obj = attrs.get("price", {})
        wot = price_obj.get("without_tax", {})
        if wot.get("value") is not None:
            base_price = float(wot["value"])

        # ── Title ─────────────────────────────────────────────────────────────
        title_el = soup.select_one("h1.productView-title")
        title = title_el.get_text(strip=True) if title_el else ""

        # ── Brand ─────────────────────────────────────────────────────────────
        brand_el = soup.select_one("h2.productView-brand a span")
        brand = brand_el.get_text(strip=True) if brand_el else None

        # ── Technical Specifications ──────────────────────────────────────────
        specifications: dict = {}
        for article in soup.select("article.productView-description"):
            h2 = article.find("h2")
            if h2 and h2.get_text(strip=True).lower() == "technical specifications":
                for row in article.select("div.productView-table-row"):
                    key_el = row.select_one("div.productView-table-header")
                    val_el = row.select_one("div.productView-table-data")
                    if key_el and val_el:
                        key = key_el.get_text(strip=True).rstrip(":")
                        val = val_el.get_text(strip=True)
                        if key and val:
                            specifications[key] = val
                break

        # ── Description (the "Description" article, not "Technical Specs") ────
        description = ""
        for article in soup.select("article.productView-description"):
            h2 = article.find("h2")
            if h2 and h2.get_text(strip=True).lower() == "description":
                # grab all text after the h2
                description = _strip_html(
                    "".join(str(t) for t in h2.next_siblings)
                )
                break

        # ── Short description fallback ────────────────────────────────────────
        if not description:
            short_el = soup.select_one(".productView-info-value--short-description")
            if short_el:
                description = short_el.get_text(strip=True)

        # ── Bulk / tiered pricing ─────────────────────────────────────────────
        price_tiers = []
        bulk_table = soup.select_one("div.bulk-price-table")
        if bulk_table:
            rows = bulk_table.select("div.productView-table-row")
            for row in rows:
                header = row.select_one("div.productView-table-header")
                data   = row.select_one("div.productView-table-data")
                if not header or not data:
                    continue
                qty_text   = header.get_text(strip=True)
                price_text = data.get_text(strip=True)

                # Skip the column-header row ("Quantity" / "Unit Price")
                if qty_text.lower() == "quantity":
                    continue

                # Parse price — strip ₹, commas, spaces
                price_clean = re.sub(r"[^\d.]", "", price_text)
                if not price_clean:
                    continue
                tier_price = float(price_clean)

                # Parse qty range: "1 - 9", "10 - 99", "100 or above"
                qty_clean = qty_text.replace(",", "")
                range_m = re.match(r"(\d+)\s*[-–]\s*(\d+)", qty_clean)
                above_m = re.match(r"(\d+)\s+or\s+above", qty_clean, re.IGNORECASE)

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

        # Use lowest tier price as the base price if BCData didn't give us one
        if base_price is None and price_tiers:
            base_price = price_tiers[0]["price"]

        # ── Categories from discovery ─────────────────────────────────────────
        categories = [category]

        # ── Build raw_data ────────────────────────────────────────────────────
        raw_data: dict = {}
        if mpn:
            raw_data["mpn"] = mpn
        if price_tiers:
            raw_data["price_tiers"] = price_tiers
        if specifications:
            raw_data["specifications"] = specifications

        if source_id is None:
            raise ValueError(f"Could not find product_id on {product_url}")

        return [{
            "source":       self.source,
            "source_id":    source_id,
            "product_name": title,
            "sku":          sku,
            "brand":        brand,
            "description":  description,
            "price":        base_price,
            "product_url":  product_url,
            "categories":   categories,
            "is_in_stock":  is_in_stock,
            "raw_data":     raw_data,
        }]
