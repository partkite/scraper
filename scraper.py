"""
Main orchestrator — runs all registered scrapers and stores results in Supabase.
Embeddings are generated inline after each product batch is upserted.
"""

import os
import time
import random
import signal
import logging
import hashlib
import asyncio
import queue
import threading
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

from dotenv import load_dotenv
from supabase import create_client, Client
from tqdm import tqdm

load_dotenv()

import asyncpg

POSTGRES_DSN = os.environ["POSTGRES_DSN"]

from scrapers.base import BaseScraper
from scrapers.robu import RobuScraper
from scrapers.makerbazar import MakerBazarScraper
from scrapers.quartzcomponents import QuartzComponentsScraper
from scrapers.evelta import EveltaScraper
from scrapers.sunrom import SunromScraper
from scrapers.electronicspices import ElectronicSpicesScraper

# ── Config ────────────────────────────────────────────────────────────────────

SUPABASE_URL  = os.getenv("SUPABASE_URL")
SUPABASE_KEY  = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
DB_BATCH_SIZE = 50

SCRAPERS: list[BaseScraper] = [
    RobuScraper(),
    MakerBazarScraper(),
    QuartzComponentsScraper(),
    EveltaScraper(),
    SunromScraper(),
    ElectronicSpicesScraper(),
]

logging.basicConfig(level=logging.ERROR, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

_stop_event = threading.Event()
_SENTINEL   = None

# ── Inline embedding worker ───────────────────────────────────────────────────

_EMBED_SENTINEL = None

def _build_embed_doc(row: dict) -> str:
    parts = [row.get("product_name") or ""]
    if row.get("brand"):
        parts.append(row["brand"])
    if row.get("categories"):
        parts.extend(row["categories"])
    if row.get("description"):
        parts.append(row["description"])
    attributes = (row.get("raw_data") or {}).get("attributes")
    if attributes:
        parts.extend(f"{k.rstrip(':')} {v}" for k, v in attributes.items())
    return " | ".join(p for p in parts if p)


async def _embed_loop(embed_q: queue.Queue):
    """
    Async loop running in a dedicated thread.
    Drains embed_q of (db_id, doc_text) pairs, calls Gemini in batches,
    writes embeddings back via a direct asyncpg connection.
    """
    from gemini import embed_batch

    BATCH = 50   # Gemini supports up to 100 per call; 50 keeps latency low
    conn  = None

    try:
        conn = await asyncpg.connect(
            dsn=POSTGRES_DSN,
            statement_cache_size=0,
            command_timeout=60,
        )

        buf_ids:  list[str] = []
        buf_docs: list[str] = []

        async def _flush():
            if not buf_ids:
                return
            try:
                vecs = await embed_batch(buf_docs)
                vec_strs = ["[" + ",".join(str(v) for v in emb) + "]" for emb in vecs]
                await conn.execute(
                    """
                    UPDATE scraped_data AS sd
                    SET    embedding = v.vec::vector
                    FROM   unnest($1::text[], $2::uuid[]) AS v(vec, id)
                    WHERE  sd.id = v.id
                    """,
                    vec_strs, buf_ids,
                )
            except Exception as e:
                log.error("Embed flush error: %s", e)
            buf_ids.clear()
            buf_docs.clear()

        while True:
            try:
                item = embed_q.get(timeout=2.0)
            except queue.Empty:
                await _flush()
                continue

            if item is _EMBED_SENTINEL:
                await _flush()
                break

            db_id, doc = item
            buf_ids.append(db_id)
            buf_docs.append(doc)

            if len(buf_ids) >= BATCH:
                await _flush()

    finally:
        if conn:
            await conn.close()


def _start_embed_thread(embed_q: queue.Queue) -> threading.Thread:
    """Spin up a thread with its own event loop running _embed_loop."""
    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(_embed_loop(embed_q))
        finally:
            loop.close()

    t = threading.Thread(target=_run, name="embed-worker", daemon=True)
    t.start()
    return t

# ── Content hash (mirrors scrapers' _content_hash) ────────────────────────────

def _content_hash(row: dict) -> str:
    key = f"{row.get('product_name')}|{row.get('price')}|{row.get('is_in_stock')}"
    return hashlib.md5(key.encode()).hexdigest()

# ── Scrape state helpers ──────────────────────────────────────────────────────

def _get_last_run(supabase: Client, source: str) -> datetime | None:
    """Derive last_run from the most recent url_hash update for this source."""
    try:
        result = (
            supabase.table("url_hashes")
            .select("updated_at")
            .eq("source", source)
            .order("updated_at", desc=True)
            .limit(1)
            .execute()
        )
        rows = result.data or []
        if rows and rows[0].get("updated_at"):
            return datetime.fromisoformat(rows[0]["updated_at"])
    except Exception as exc:
        log.error("Failed to get last_run for %s: %s", source, exc)
    return None


def _load_url_hashes(supabase: Client, source: str) -> dict[str, str]:
    """Load all url→hash pairs for a source from the url_hashes table."""
    try:
        # Paginate — Supabase default limit is 1000
        hashes = {}
        offset = 0
        while True:
            result = (
                supabase.table("url_hashes")
                .select("url,hash")
                .eq("source", source)
                .range(offset, offset + 999)
                .execute()
            )
            rows = result.data or []
            for r in rows:
                hashes[r["url"]] = r["hash"]
            if len(rows) < 1000:
                break
            offset += 1000
        return hashes
    except Exception as exc:
        log.error("Failed to load url_hashes for %s: %s", source, exc)
        return {}


def _save_url_hashes(supabase: Client, source: str, new_hashes: dict[str, str]):
    """Upsert changed/new url hashes in batches."""
    if not new_hashes:
        return
    try:
        rows = [
            {"source": source, "url": url, "hash": h, "updated_at": datetime.now(timezone.utc).isoformat()}
            for url, h in new_hashes.items()
        ]
        for i in range(0, len(rows), DB_BATCH_SIZE):
            supabase.table("url_hashes").upsert(
                rows[i:i + DB_BATCH_SIZE], on_conflict="source,url"
            ).execute()
    except Exception as exc:
        log.error("Failed to save url_hashes for %s: %s", source, exc)

# ── DB helpers ────────────────────────────────────────────────────────────────

def _upsert_with_retry(supabase: Client, table: str, rows: list[dict], conflict_col: str, max_retries: int = 4):
    for attempt in range(1, max_retries + 1):
        try:
            supabase.table(table).upsert(rows, on_conflict=conflict_col).execute()
            return
        except Exception as exc:
            if attempt == max_retries:
                log.error("DB upsert failed (%s) after %d attempts: %s", table, max_retries, exc)
                return
            wait = 2 ** attempt + random.uniform(0, 1)
            log.warning("DB upsert error (%s), retry %d/%d in %.1fs: %s", table, attempt, max_retries, wait, exc)
            time.sleep(wait)


def _upsert(supabase: Client, rows: list[dict], table: str, conflict_col: str):
    _upsert_with_retry(supabase, table, rows, conflict_col)


def _upsert_products_returning_ids(supabase: Client, rows: list[dict]) -> dict[str, str]:
    for attempt in range(1, 5):
        try:
            result = (
                supabase.table("scraped_data")
                .upsert(rows, on_conflict="source,source_id")
                .execute()
            )
            return {r["source_id"]: r["id"] for r in result.data}
        except Exception as exc:
            if attempt == 4:
                log.error("DB upsert failed (scraped_data) after 4 attempts: %s", exc)
                return {}
            wait = 2 ** attempt + random.uniform(0, 1)
            log.warning("DB upsert error (scraped_data), retry %d/4 in %.1fs: %s", attempt, wait, exc)
            time.sleep(wait)
    return {}


def _variant_writer(supabase: Client, q: queue.Queue, counter: list):
    buffer = []
    while True:
        item = q.get()
        if item is _SENTINEL:
            break
        buffer.extend(item)
        if len(buffer) >= DB_BATCH_SIZE:
            _upsert(supabase, buffer, "product_variants", "scraped_data_id,source_id")
            counter[0] += len(buffer)
            buffer.clear()
    if buffer:
        _upsert(supabase, buffer, "product_variants", "scraped_data_id,source_id")
        counter[0] += len(buffer)


def _product_writer(supabase: Client, source: str, in_q: queue.Queue,
                    variant_q: queue.Queue, product_counter: list,
                    hash_counter: list, url_hashes: dict,
                    changed_hashes: dict, hash_lock: threading.Lock,
                    bar: tqdm):
    """
    Dedicated thread: reads (product_rows, variant_rows) from in_q,
    upserts products, resolves variant FK ids, forwards variants to variant_q.
    Also flushes url_hashes to DB every HASH_FLUSH_EVERY changes.
    """
    HASH_FLUSH_EVERY = 200
    pending_hashes: dict[str, str] = {}

    while True:
        item = in_q.get()
        if item is _SENTINEL:
            break

        product_rows, variant_rows = item

        if not product_rows:
            bar.update(1)
            continue

        id_map = _upsert_products_returning_ids(supabase, product_rows)
        product_counter[0] += len(product_rows)
        bar.update(len(product_rows))

        # Track changed hashes
        for row in product_rows:
            url = row.get("product_url") or row.get("source_id", "")
            h   = _content_hash(row)
            if url_hashes.get(url) != h:
                pending_hashes[url] = h

        # Flush hashes periodically
        if len(pending_hashes) >= HASH_FLUSH_EVERY:
            _save_url_hashes(supabase, source, pending_hashes)
            with hash_lock:
                changed_hashes.update(pending_hashes)
            pending_hashes = {}

        # Resolve and forward variants
        if variant_rows and id_map:
            resolved = []
            for v in variant_rows:
                sid = id_map.get(v.get("_product_source_id"))
                if sid:
                    v = {k: val for k, val in v.items() if k != "_product_source_id"}
                    v["scraped_data_id"] = sid
                    resolved.append(v)
            if resolved:
                variant_q.put(resolved)

    # Final flush of remaining hashes
    if pending_hashes:
        _save_url_hashes(supabase, source, pending_hashes)
        with hash_lock:
            changed_hashes.update(pending_hashes)

# ── Per-scraper runner ────────────────────────────────────────────────────────

def _run_scraper(scraper: BaseScraper, supabase: Client, force_full: bool = False):
    if force_full:
        full = True
        scraper.since      = None
        scraper.url_hashes = {}
    else:
        last_run = _get_last_run(supabase, scraper.source)
        full     = _is_full_scan(last_run)
        if not full:
            scraper.since      = last_run
            scraper.url_hashes = _load_url_hashes(supabase, scraper.source)
        else:
            scraper.since      = None
            scraper.url_hashes = {}

    mode = "full" if full else f"incremental since {scraper.since.date()}"
    tqdm.write(f"[{scraper.source}] Starting ({mode})...")

    total, total_pages = scraper.total_pages()

    if total == 0:
        tqdm.write(f"[{scraper.source}] Nothing to scrape.")
        return

    # Queues and shared state
    product_q       = queue.Queue(maxsize=scraper.workers * 4)
    variant_q       = queue.Queue(maxsize=scraper.workers * 8)
    product_counter = [0]
    variant_counter = [0]
    changed_hashes  = {}
    hash_lock       = threading.Lock()
    has_variants    = False

    bar = tqdm(total=total, desc=scraper.source, unit="product", dynamic_ncols=True)

    vwriter = threading.Thread(
        target=_variant_writer, args=(supabase, variant_q, variant_counter), daemon=True
    )
    pwriter = threading.Thread(
        target=_product_writer,
        args=(supabase, scraper.source, product_q, variant_q,
              product_counter, [0], scraper.url_hashes,
              changed_hashes, hash_lock, bar),
        daemon=True,
    )
    vwriter.start()
    pwriter.start()

    try:
        with ThreadPoolExecutor(max_workers=scraper.workers, thread_name_prefix=scraper.source) as pool:
            futures = {
                pool.submit(scraper.fetch_page, p): p
                for p in range(1, total_pages + 1)
            }
            for future in as_completed(futures):
                if _stop_event.is_set():
                    for f in futures:
                        f.cancel()
                    break
                try:
                    result = future.result()
                    if isinstance(result, tuple):
                        product_rows, variant_rows = result
                        has_variants = has_variants or bool(variant_rows)
                    else:
                        product_rows, variant_rows = result, []
                    product_q.put((product_rows, variant_rows))
                except Exception as exc:
                    log.error("[%s] Item %d failed: %s", scraper.source, futures[future], exc)
    except KeyboardInterrupt:
        pass
    finally:
        bar.close()

    # Signal writers to finish
    product_q.put(_SENTINEL)
    pwriter.join()
    variant_q.put(_SENTINEL)
    vwriter.join()

    if has_variants:
        tqdm.write(f"[{scraper.source}] Done — {product_counter[0]} products, {variant_counter[0]} variants stored.")
    else:
        tqdm.write(f"[{scraper.source}] Done — {product_counter[0]} products stored.")

# ── Entry point ───────────────────────────────────────────────────────────────

def _is_full_scan(last_run: datetime | None) -> bool:
    """Returns True if enough days have passed since last full scan, or never run."""
    try:
        freq = int(os.getenv("FULL_SCAN_FREQUENCY", "7"))
    except ValueError:
        freq = 7
    if last_run is None:
        return True
    age_days = (datetime.now(timezone.utc) - last_run).total_seconds() / 86400
    return age_days >= freq


def _rescan_interval_seconds() -> float | None:
    """Returns RE_SCAN_FREQUENCY in seconds, or None if not set / invalid."""
    val = os.getenv("RE_SCAN_FREQUENCY")
    if not val:
        return None
    try:
        hours = float(val)
        return hours * 3600
    except ValueError:
        log.error("Invalid RE_SCAN_FREQUENCY value: %s", val)
        return None


def _run_all(supabase: Client, only: str | None = None, force_full: bool = False):
    """Run scrapers in parallel. Pass only=<source> to run a single one."""
    targets = [s for s in SCRAPERS if only is None or s.source == only]
    if not targets:
        available = ", ".join(s.source for s in SCRAPERS)
        tqdm.write(f"Unknown source '{only}'. Available: {available}")
        return
    with ThreadPoolExecutor(max_workers=len(targets), thread_name_prefix="scraper") as pool:
        futures = {pool.submit(_run_scraper, s, supabase, force_full): s.source for s in targets}
        for future in as_completed(futures):
            if _stop_event.is_set():
                break
            exc = future.exception()
            if exc:
                log.error("[%s] Scraper crashed: %s", futures[future], exc)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="PartKite scraper")
    parser.add_argument(
        "--only", metavar="SOURCE",
        help=f"Run a single scraper. Options: {', '.join(s.source for s in SCRAPERS)}",
    )
    parser.add_argument(
        "--full", action="store_true",
        help="Force a full rescrape, ignoring incremental state.",
    )
    args = parser.parse_args()

    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
    interval = _rescan_interval_seconds()

    while True:
        _run_all(supabase, only=args.only, force_full=args.full)

        if _stop_event.is_set() or interval is None:
            break

        tqdm.write(f"All scrapers done. Next run in {os.getenv('RE_SCAN_FREQUENCY')}h — Ctrl+C to stop.")
        slept = 0.0
        while slept < interval:
            if _stop_event.is_set():
                break
            time.sleep(min(5, interval - slept))
            slept += 5


if __name__ == "__main__":
    def _handle_sigint(sig, frame):
        if not _stop_event.is_set():
            tqdm.write("Ctrl+C — stopping gracefully after current pages finish...")
            _stop_event.set()

    signal.signal(signal.SIGINT, _handle_sigint)
    main()
