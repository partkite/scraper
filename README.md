**Scraping makerbazar.in, robu.in, and evelta.com**

- **Purpose**: Document safe, reliable steps to enumerate and fetch product data from MakerBazar (Shopify storefront), Robu.in (WooCommerce store), and Evelta.com (BigCommerce). Follow site robots, be polite, and prefer APIs/sitemaps over scraping pages when possible.

**Common rules**
- **Respect robots.txt**: Check the site root `/robots.txt` for Disallow/Crawl-delay and Sitemap entries.
- **Rate limits & backoff**: Start conservatively (0.2–1 req/s), add jitter, obey `Retry-After`, and back off on 429/5xx.
- **Ask for permission**: Consider asking site owners for a bulk export where appropriate.

**MakerBazar (makerbazar.in)**
- **Sitemap**: The store exposes product sitemaps (e.g. `https://makerbazar.in/sitemap_products_1.xml`). Use sitemap entries to enumerate product pages.
- **Direct product JSON**: For a product URL `https://makerbazar.in/products/<handle>` you can fetch JSON at `https://makerbazar.in/products/<handle>.json`.
  - Example:
    ```bash
    curl -s 'https://makerbazar.in/products/bo-motor-single-shaft.json' | jq .
    ```


**Robu.in (robu.in)**

- **WooCommerce Store API**: Robu exposes the Store API at `/wp-json/wc/store/products` which often responds without auth for public product data (e.g. `/wp-json/wc/store/products/62296`).
  - Single product example:
    ```bash
    curl -s 'https://robu.in/wp-json/wc/store/products/62296' | jq .
    ```
  - Paginated listing (per_page & page):
    ```bash
    curl -sI 'https://robu.in/wp-json/wc/store/products?per_page=1' | grep -i X-WP-Total
    ```
    - The headers `X-WP-Total` and `X-WP-TotalPages` tell you the total items and pages.
    - Iterate `?per_page=100&page=1..N` until you fetch all products.
- **Recommended workflow**:
  1. Use `X-WP-Total` header from a test request to discover total product count.
  2. Use `per_page=100` (or the maximum allowed) and loop pages with polite delays.




**Evelta.com (evelta.com)**
- **Platform**: BigCommerce Stencil store. Uses a hybrid data-loading approach: static page HTML + dynamic API calls.
- **Getting the product count (fast method without scraping everything)**:
  - Fetch `/sitemap.php` (HTML, not XML) to extract all category links from the navigation.
  - For each category, fetch only the **first page** (e.g., `GET /integrated-circuits-ics/data-converter-ics/`).
  - Parse the text `(Showing 24 of 29)` from each category page to extract the `total` count.
  - Sum across all categories to get the store-wide product count.
  - This approach requires only **one request per category**, not per product.
- **Scraping product data (efficient pagination approach)**:
  - Each category page displays **24 products per page** as `<article class="card">` blocks.
  - Pagination uses `?page=1`, `?page=2`, etc. Check for `<li class="pagination-item pagination-item--next">` to detect if more pages exist.
  - From each product card, extract:
    - **Product ID**: `<input type="hidden" name="product_id" value="38876"/>`
    - **URL**: `<a class="card-figure-link" href="https://evelta.com/...">` 
    - **Title**: `<img alt="Product Name">` attribute
    - **Price**: `<span data-product-price-without-tax class="price...">₹168.30</span>`
    - **Stock**: `<div class="card-stock card-stock--inStock">10 in stock</div>`
  - This approach gives you **24 complete product records per HTTP request**, avoiding the need to fetch individual product pages or make POST calls unless you need deeper data (bulk discount tiers, full descriptions).
- **Advanced: Dynamic attributes (if needed)**:
  - Product pages embed `BCData` JS variable with attributes (sku, price, stock, purchasable).
  - Runtime details (variant prices, stock confirmation) are fetched via `POST /remote/v1/product-attributes/<product_id>` with session cookies and CSRF headers.
  - Only use this endpoint if you need variant-level or bulk discount data not visible on category pages.
- **Recommended workflow**:
  1. Parse `/sitemap.php` to extract all category URLs.
  2. Fetch the first page of each category to count total products (regex parse `Showing X of Y`).
  3. For full product catalog: iterate through category pages, paginating with `?page=2`, `?page=3`, etc.
  4. Parse the 24 product cards per page using regex or HTML parser (BeautifulSoup).
  5. If you need variant or bulk-discount details, fetch the individual product page and call the POST endpoint, but this is optional for basic enumeration.
