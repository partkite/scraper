"""
ElectronicSpices.com scraper — custom platform.
Pipeline:
  1. Fetch https://electronicspices.com/sitemap.xml → extract /product/ URLs
  2. Fetch each product page → parse JSON-LD (primary) or HTML selectors (fallback)
  3. Transform → scraped_data row
"""

import io
import json
import logging
import re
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

SITEMAP_URL = "https://electronicspices.com/sitemap.xml"

REFERERS = [
    "https://electronicspices.com/",
    "https://electronicspices.com/product-category/all-electronics-components",
    "https://www.google.com/",
]

_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def _content_hash(row: dict) -> str:
    key = f"{row.get('product_name')}|{row.get('price')}|{row.get('is_in_stock')}"
    return hashlib.md5(key.encode()).hexdigest()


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


def _parse_price(text: str) -> float | None:
    """Extract numeric price from strings like 'Rs. 899.00' or '899.00'."""
    if not text:
        return None
    m = re.search(r"[\d,]+(?:\.\d+)?", text.replace(",", ""))
    if m:
        try:
            return float(m.group())
        except ValueError:
            pass
    return None


class ElectronicSpicesScraper(BaseScraper):
    source     = "electronicspices.com"
    workers    = 4
    rate_limit = 2.0

    def __init__(self):
        self._bucket = TokenBucket(self.rate_limit)
        self._urls: list[str] = []

    def _get(self, url: str, params=None):
        return anti_bot.get(url, params=params, bucket=self._bucket, referers=REFERERS)

    # ── Step 1: parse sitemap ─────────────────────────────────────────────────

    def total_pages(self) -> tuple[int, int]:
        tqdm.write("[electronicspices] Fetching sitemap...")
        resp = self._get(SITEMAP_URL)

        import io
        all_urls: list[str] = []
        _PROD_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        current_loc = None

        for event, elem in ElementTree.iterparse(io.BytesIO(resp.content), events=("start", "end")):
            if event == "end" and elem.tag == f"{_PROD_NS}loc":
                current_loc = elem.text.strip() if elem.text else None
            elif event == "end" and elem.tag == f"{_PROD_NS}url":
                if current_loc and "/product/" in current_loc:
                    all_urls.append(current_loc)
                current_loc = None
                elem.clear()  # free memory

        # Deduplicate pack-size variants (-Npcs / -Npc suffix)
        _PACK_RE = re.compile(r"-\d+pcs?/?$", re.IGNORECASE)
        seen: dict[str, str] = {}
        for u in all_urls:
            base = _PACK_RE.sub("", u.rstrip("/"))
            if base not in seen:
                seen[base] = u
            elif _PACK_RE.search(seen[base]):
                seen[base] = u

        before = len(all_urls)
        self._urls = list(seen.values())
        dropped = before - len(self._urls)

        total = len(self._urls)
        tqdm.write(f"[electronicspices] Found {total} product URLs ({dropped} pack-size variants skipped).")
        return total, total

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

    @staticmethod
    def _extract_specifications(soup: BeautifulSoup) -> dict:
        """
        Parse the 'Specifications:' bullet list.
        HTML: <div class="mb-2"><strong>Specifications:</strong><ul><li>Key: Value</li>...</ul></div>
        Returns a dict for structured items (Key: Value) and stores plain items under their text.
        """
        specs: dict = {}
        for div in soup.find_all("div", class_="mb-2"):
            strong = div.find("strong")
            if not strong or "specification" not in strong.get_text(strip=True).lower():
                continue
            ul = div.find("ul")
            if not ul:
                break
            for li in ul.find_all("li"):
                text = li.get_text(separator=" ", strip=True)
                text = re.sub(r"\s+", " ", text)
                if ":" in text:
                    key, _, val = text.partition(":")
                    key = key.strip()
                    val = val.strip()
                    if key and val:
                        specs[key] = val
                elif text:
                    specs[text] = "✓"
            break
        return specs

    @staticmethod
    def _extract_pack_sizes(soup: BeautifulSoup) -> list[dict]:
        """
        'Available in Pack Of' buttons — each links to a separate product URL.
        HTML: <button ...>50<br><small><i>₹29/-</i></small></button>
        Stored in raw_data for reference only (each URL is its own scraped product).
        """
        from bs4 import NavigableString
        packs = []
        for btn in soup.find_all("button", class_="interlinkbutton"):
            onclick = btn.get("onclick", "")
            url_m   = re.search(r"window\.location\.href\s*=\s*'([^']+)'", onclick)
            url     = url_m.group(1) if url_m else None

            # qty is the first direct NavigableString child (before <br>)
            qty = None
            for child in btn.children:
                if isinstance(child, NavigableString):
                    text = child.strip()
                    if text:
                        qty = text
                        break

            small     = btn.find("small")
            price_val = _parse_price(small.get_text(strip=True) if small else "")
            active    = "interlinkbuttonactive" in btn.get("class", [])
            if qty:
                packs.append({"qty": qty, "price": price_val, "url": url, "active": active})
        return packs

    def _transform(self, soup: BeautifulSoup, product_url: str) -> list[dict]:
        # ── Try JSON-LD first ─────────────────────────────────────────────────
        product_ld    = {}
        breadcrumb_ld = {}

        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "", strict=False)
            except (json.JSONDecodeError, TypeError):
                continue
            t = data.get("@type", "")
            if t == "Product":
                product_ld = data
            elif t == "BreadcrumbList":
                breadcrumb_ld = data

        if product_ld:
            rows = self._from_jsonld(product_ld, breadcrumb_ld, product_url)
        else:
            rows = self._from_html(soup, product_url)

        # Inject pack sizes into raw_data (shared by both paths)
        pack_sizes = self._extract_pack_sizes(soup)
        if pack_sizes and rows:
            rows[0]["raw_data"]["pack_sizes"] = pack_sizes

        # Inject specifications into raw_data (shared by both paths)
        specifications = self._extract_specifications(soup)
        if specifications and rows:
            rows[0]["raw_data"]["specifications"] = specifications

        return rows

    # ── JSON-LD path ──────────────────────────────────────────────────────────

    def _from_jsonld(self, product_ld: dict, breadcrumb_ld: dict, product_url: str) -> list[dict]:
        sku       = product_ld.get("sku") or None
        source_id = sku
        if not source_id:
            raise ValueError(f"No SKU in JSON-LD on {product_url}")

        name        = product_ld.get("name", "")
        description = _strip_html(product_ld.get("description", ""))
        brand       = (product_ld.get("brand") or {}).get("name") or None

        offers      = product_ld.get("offers", {})
        price       = None
        is_in_stock = False

        raw_price = offers.get("price")
        if raw_price is not None:
            try:
                price = float(str(raw_price).replace(",", ""))
            except ValueError:
                pass

        availability = offers.get("availability", "")
        is_in_stock  = "InStock" in availability

        categories = []
        for item in breadcrumb_ld.get("itemListElement", []):
            pos      = item.get("position", 0)
            name_bc  = item.get("name", "").strip()
            item_url = item.get("item", "")
            if pos == 1:
                continue
            if "/product/" in item_url:
                continue
            if name_bc:
                categories.append(name_bc.title())

        return [{
            "source":       self.source,
            "source_id":    source_id,
            "product_name": name,
            "sku":          sku,
            "brand":        brand,
            "description":  description,
            "price":        price,
            "product_url":  product_url,
            "categories":   categories,
            "is_in_stock":  is_in_stock,
            "raw_data":     {},
        }]

    # ── HTML fallback path ────────────────────────────────────────────────────

    def _from_html(self, soup: BeautifulSoup, product_url: str) -> list[dict]:
        # SKU — <p><strong>SKU</strong>: 6156BG</p>
        sku = None
        for p in soup.find_all("p"):
            strong = p.find("strong")
            if strong and strong.get_text(strip=True) == "SKU":
                text = p.get_text(separator=" ", strip=True)
                m = re.search(r"SKU\s*[:\-]\s*(\S+)", text)
                if m:
                    sku = m.group(1)
                    break

        # Also try bulk order form hidden input as backup
        if not sku:
            inp = soup.find("input", {"name": "product_sku"})
            if inp:
                sku = inp.get("value")

        if not sku:
            raise ValueError(f"No SKU found (HTML fallback) on {product_url}")

        source_id = sku

        # Title — <h1 class="font-size-25 ...">
        h1 = soup.find("h1", class_="font-size-25")
        name = h1.get_text(strip=True) if h1 else ""

        # Price — <span id="proprice">899.00</span>
        price = None
        proprice_span = soup.find("span", id="proprice")
        if proprice_span:
            price = _parse_price(proprice_span.get_text(strip=True))

        # Fallback: var proprice = 899.00 in inline script
        if price is None:
            for script in soup.find_all("script"):
                text = script.string or ""
                m = re.search(r"var\s+proprice\s*=\s*([\d.]+)", text)
                if m:
                    try:
                        price = float(m.group(1))
                    except ValueError:
                        pass
                    break

        # MRP — <del class="font-size-20 ...">Rs. 999.00</del>
        mrp = None
        del_tag = soup.find("del", class_="font-size-20")
        if del_tag:
            mrp = _parse_price(del_tag.get_text(strip=True))

        # Stock — buy/add-to-cart buttons present = in stock
        is_in_stock = bool(
            soup.find("a", class_="buyNow") or
            soup.find("a", class_="addtoCart")
        )

        # Brand — default for this site
        brand = "Electronic Spices"

        # Description — product description div (first .mb-2 with real text content)
        description = ""
        desc_div = soup.find("div", class_="mb-2")
        if desc_div:
            description = re.sub(r"\s+", " ", desc_div.get_text(separator=" ", strip=True))

        # Categories — breadcrumb ol.breadcrumb, skip Home + active (last) item
        categories = []
        breadcrumb = soup.find("ol", class_="breadcrumb")
        if breadcrumb:
            items = breadcrumb.find_all("li", class_="breadcrumb-item")
            for li in items:
                if "active" in li.get("class", []):
                    continue
                a = li.find("a")
                if not a:
                    continue
                text = a.get_text(strip=True)
                if text.lower() == "home":
                    continue
                categories.append(text.title())

        return [{
            "source":       self.source,
            "source_id":    source_id,
            "product_name": name,
            "sku":          sku,
            "brand":        brand,
            "description":  description,
            "price":        price,
            "product_url":  product_url,
            "categories":   categories,
            "is_in_stock":  is_in_stock,
            "raw_data":     {"mrp": mrp} if mrp else {},
        }]
