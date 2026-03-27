"""
Anti-bot detection utilities.
Uses curl_cffi for TLS/JA3/HTTP2 browser fingerprint impersonation.
"""

import time
import random
import logging
import threading

from curl_cffi import requests as curl_requests

logging.getLogger(__name__).setLevel(logging.ERROR)
log = logging.getLogger(__name__)

# ── Browser impersonation targets (rotated per session) ───────────────────────
IMPERSONATE_TARGETS = [
    "chrome124",
    "chrome131",
    "chrome133a",
    "chrome136",
    "firefox133",
    "firefox135",
    "edge101",
]

ACCEPT_LANGUAGES = [
    "en-US,en;q=0.9",
    "en-GB,en;q=0.9,en-US;q=0.8",
    "en-US,en;q=0.8",
    "en-IN,en;q=0.9,en-US;q=0.8",
]

# ── Token bucket rate limiter ─────────────────────────────────────────────────

class TokenBucket:
    """Thread-safe token bucket for rate limiting."""

    def __init__(self, rate: float):
        self._rate   = rate
        self._tokens = rate
        self._last   = time.monotonic()
        self._lock   = threading.Lock()

    def acquire(self):
        with self._lock:
            now = time.monotonic()
            self._tokens = min(self._rate, self._tokens + (now - self._last) * self._rate)
            self._last = now
            if self._tokens >= 1:
                self._tokens -= 1
                return
            wait = (1 - self._tokens) / self._rate
        time.sleep(wait)
        self.acquire()

# ── Per-thread session manager ────────────────────────────────────────────────

_local = threading.local()


def _new_session() -> curl_requests.Session:
    target = random.choice(IMPERSONATE_TARGETS)
    s = curl_requests.Session(impersonate=target)
    s.headers.update({
        "Accept-Language": random.choice(ACCEPT_LANGUAGES),
        "Accept-Encoding": "gzip, deflate",
        "DNT":             str(random.randint(0, 1)),
    })
    return s


def _get_session() -> curl_requests.Session:
    """Thread-local session, recycled every 15–35 requests to rotate fingerprint."""
    if not hasattr(_local, "session"):
        _local.session    = _new_session()
        _local.req_count  = 0
        _local.recycle_at = random.randint(15, 35)

    _local.req_count += 1
    if _local.req_count >= _local.recycle_at:
        _local.session.close()
        _local.session    = _new_session()
        _local.req_count  = 0
        _local.recycle_at = random.randint(15, 35)

    return _local.session


def force_recycle():
    """Force the current thread's session to recycle on the next request."""
    if hasattr(_local, "recycle_at"):
        _local.req_count = _local.recycle_at

# ── Human-like jitter ─────────────────────────────────────────────────────────

def jitter(min_s: float = 0.3, max_s: float = 1.2):
    time.sleep(random.uniform(min_s, max_s))

# ── Main HTTP GET ─────────────────────────────────────────────────────────────

def get(
    url: str,
    params: dict | None = None,
    bucket: TokenBucket | None = None,
    referers: list[str] | None = None,
    max_retries: int = 6,
) -> curl_requests.Response:
    """
    Rate-limited, anti-bot GET with TLS/JA3/HTTP2 browser impersonation.
    Rotates browser fingerprint on 403, backs off on 429.
    """
    for attempt in range(1, max_retries + 1):
        if bucket:
            bucket.acquire()
        jitter()

        session = _get_session()
        headers = {}
        if referers:
            headers["Referer"] = random.choice(referers)

        try:
            resp = session.get(url, params=params, headers=headers, timeout=30)
        except Exception as exc:
            wait = 2 ** attempt + random.uniform(0, 1)
            log.warning("Request error (%s), retry %d/%d in %.1fs", exc, attempt, max_retries, wait)
            force_recycle()
            time.sleep(wait)
            continue

        if resp.status_code == 403:
            wait = 2 ** attempt + random.uniform(2, 5)
            log.warning("403 Forbidden — rotating fingerprint, retry %d/%d in %.1fs",
                        attempt, max_retries, wait)
            force_recycle()
            time.sleep(wait)
            continue

        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 2 ** attempt))
            log.warning("429 Rate limited — waiting %ds (attempt %d/%d)", retry_after, attempt, max_retries)
            time.sleep(retry_after + random.uniform(1, 4))
            continue

        if resp.status_code >= 500:
            wait = 2 ** attempt + random.uniform(0, 2)
            log.warning("Server error %d, retry %d/%d in %.1fs", resp.status_code, attempt, max_retries, wait)
            time.sleep(wait)
            continue

        resp.raise_for_status()
        return resp

    raise RuntimeError(f"Failed to GET {url} after {max_retries} retries")
