# Scraped Data — Fields by Source

## Common fields (all sources)

| Field | Description |
|---|---|
| `source` | Distributor name |
| `source_id` | Product ID on the source site |
| `product_name` | Product title |
| `description` | Product description |
| `sku` | SKU / part number |
| `brand` | Brand or vendor |
| `price` | Base price in INR |
| `product_url` | Product page URL |
| `categories` | Array of category strings |
| `is_in_stock` | Stock availability |

---

## `raw_data` extra fields by source

| Source | Field | Description |
|---|---|---|
| `evelta.com` | `mpn` | Manufacturer part number |
| `evelta.com` | `price_tiers` | Bulk pricing: `[{min_qty, max_qty, price}]` |
| `sunrom.com` | `price_tiers` | Quantity pricing: `[{min_qty, max_qty, price}]` |
| `makerbazar.in` | `published_at` | Shopify published timestamp |
| `quartzcomponents.com` | `published_at` | Shopify published timestamp |
| `electronicspices.com` | `mrp` | Original MRP before discount |
| `electronicspices.com` | `pack_sizes` | Pack options: `[{qty, price, url, active}]` |
| `robu.in` | `attributes` | Key-value spec map: `{"Capacitance:": "100µF", "Voltage Rating (V):": "25", ...}` |

---

## Variants (separate table)

Only `makerbazar.in` and `quartzcomponents.com` produce variant rows when a product has multiple options (e.g. pack sizes, colours).

| Field | Description |
|---|---|
| `title` | Variant label (e.g. `"100pcs"`) |
| `sku` | Variant SKU |
| `price` | Variant price in INR |
| `is_available` | Variant stock status |
